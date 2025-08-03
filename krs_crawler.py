"""
Kentucky Revised Statutes crawler
=================================

This script scrapes the Kentucky Revised Statutes (KRS) from the
Legislative Research Commission’s website one title at a time.  It
respectfully observes the site’s robots.txt directives, limits the
rate of HTTP requests, and backs off on `429`/`503` responses.  Each
section is downloaded as a PDF, parsed to extract the section number,
catchline, body text and effective date, and written to a JSON Lines
file that is ready for use with a vector database.  Raw responses
are cached into an ``html_cache`` directory for auditing and
re‑processing.

The script is modular: high level functions handle fetching and
parsing of titles, chapters and sections; there is an entry point
``main()`` that accepts optional command line arguments for
customising the range of titles to scrape.  If an optional section’s
text is longer than approximately two thousand tokens (~8k
characters), the text is split into overlapping chunks of 600 words
with a 100 word overlap and each chunk is written to the output file
with an ``_c<idx>`` suffix on its ``id``.

At the bottom of this file there is a short README describing how to
set up and run the crawler.
"""

import argparse
import json
import logging
import os
import re
import sys
import time
import io 
from pdfminer.high_level import extract_text as pdf_extract_text
from dataclasses import dataclass
from datetime import datetime
from typing import Iterator, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup
from pdfminer.pdfparser import PDFSyntaxError
from tqdm import tqdm


# ----------------------------------------------------------------------------
# Configuration

# User agent string to identify our crawler.  Including contact
# information in the UA is good practice for automated tools.
USER_AGENT = (
    "Mozilla/5.0 (compatible; KRS Crawler/1.0; +https://example.com/contact)"
)

# Base URL for statutes.  Most relative links are resolved against this
# prefix.
BASE_URL = "https://apps.legislature.ky.gov/law/statutes/"

# Output directory for cached raw responses.  It will be created if
# missing.  Each section’s source (the PDF body returned by
# `statute.aspx?id=`) is stored here for audit purposes.  We call it
# ``html_cache`` to match the specification even though the content is a
# PDF.
CACHE_DIR = "html_cache"

# Minimum delay between HTTP requests in seconds.  The remote site is
# sensitive to load; the caller must never send more than one request
# per second.
REQUEST_DELAY = 1.0

# Maximum number of back‑off attempts when encountering 429/503
# responses.  Back‑off delays increase exponentially up to this many
# retries.
MAX_BACKOFF_ATTEMPTS = 5


logger = logging.getLogger(__name__)


def roman_to_int(roman: str) -> int:
    """Convert a Roman numeral to an integer.

    Handles only the numerals used in KRS titles (I–XIII).  If the
    conversion fails, returns zero.
    """
    roman = roman.upper()
    roman_map = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    total = 0
    prev = 0
    for ch in reversed(roman):
        value = roman_map.get(ch, 0)
        if value < prev:
            total -= value
        else:
            total += value
            prev = value
    return total


class RateLimitedSession:
    """Requests session enforcing a minimum delay between requests.

    The session encapsulates a ``requests.Session`` object and
    enforces a configurable delay between outgoing HTTP requests.  It
    also implements exponential back‑off on 429/503 responses.  All
    headers needed for polite fetching are attached to each request.
    """

    def __init__(self, delay: float = REQUEST_DELAY) -> None:
        self.session = requests.Session()
        self.delay = delay
        self._last_request_time = 0.0
        self.session.headers.update({"User-Agent": USER_AGENT})

    def fetch(self, url: str, *, stream: bool = False) -> requests.Response:
        """Fetch a URL, respecting rate limits and handling back‑off.

        Parameters
        ----------
        url: str
            The URL to fetch.
        stream: bool, optional
            Pass ``True`` to stream the response body (useful for large
            PDFs).

        Returns
        -------
        requests.Response
            A response object with status code 200.

        Raises
        ------
        requests.HTTPError
            When the final response is not successful after retries.
        """
        attempts = 0
        while True:
            # Enforce minimum delay between requests
            now = time.time()
            elapsed = now - self._last_request_time
            if elapsed < self.delay:
                time.sleep(self.delay - elapsed)
            try:
                resp = self.session.get(url, stream=stream, timeout=30)
            except Exception as exc:
                logger.warning("Request to %s failed (%s)", url, exc)
                attempts += 1
                if attempts > MAX_BACKOFF_ATTEMPTS:
                    raise
                sleep_time = (2 ** (attempts - 1)) * self.delay
                logger.info("Retrying after %.1f seconds", sleep_time)
                time.sleep(sleep_time)
                continue
            self._last_request_time = time.time()
            # Handle back‑off for 429/503
            if resp.status_code in (429, 503):
                attempts += 1
                if attempts > MAX_BACKOFF_ATTEMPTS:
                    resp.raise_for_status()
                sleep_time = (2 ** (attempts - 1)) * self.delay
                logger.info(
                    "Received %s for %s; backing off %.1f seconds",
                    resp.status_code,
                    url,
                    sleep_time,
                )
                time.sleep(sleep_time)
                continue
            resp.raise_for_status()
            return resp


def check_robots_allowed() -> bool:
    """Inspect robots.txt to see if scraping is permitted.

    Returns ``True`` if there is no rule disallowing access to the
    statutes pages.  If robots.txt is missing or cannot be fetched,
    this function conservatively assumes that scraping is allowed.
    """
    robots_url = "https://legislature.ky.gov/robots.txt"
    try:
        resp = requests.get(robots_url, timeout=15)
        if resp.status_code != 200:
            return True
        disallows = []
        for line in resp.text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            # lines are of the form "Disallow: /path"
            parts = [p.strip() for p in line.split(":", 1)]
            if len(parts) == 2 and parts[0].lower() == "disallow":
                disallows.append(parts[1])
        # If any disallowed path includes /law/statutes, disallow
        for path in disallows:
            if path == "/":
                return False
            if path.startswith("/law/statutes"):
                return False
        return True
    except Exception as exc:
        logger.warning("Could not fetch robots.txt (%s); assuming allowed", exc)
        return True


@dataclass
class SectionMeta:
    """Container for metadata about a statute section."""

    title_num: int
    title_name: str
    chapter_num: int
    chapter_name: str
    section_num: str
    catchline: str
    effective_date: Optional[str]
    text: str
    source_url: str

    def to_json(self, base_id: str, chunk_idx: Optional[int] = None) -> dict:
        """Convert to a JSON‑serialisable dictionary with proper id.

        If ``chunk_idx`` is provided (zero‑based), append "_c<n>" to
        ``id`` where ``n`` is ``chunk_idx + 1`` (starting at 1).
        """
        # Pad title and chapter numbers to three digits each
        title_id = f"{self.title_num:03d}"
        chap_id = f"{self.chapter_num:03d}"
        # Numeric part of section for ID (strip non‑digits)
        sec_numeric = re.sub(r"\D", "", self.section_num)
        sec_id = sec_numeric.zfill(3)
        base = f"KRS-{title_id}-{chap_id}-{sec_id}"
        if chunk_idx is not None:
            full_id = f"{base}_c{chunk_idx + 1}"
        else:
            full_id = base
        return {
            "id": full_id,
            "title_num": self.title_num,
            "title_name": self.title_name,
            "chapter_num": self.chapter_num,
            "chapter_name": self.chapter_name,
            "section_num": self.section_num,
            "catchline": self.catchline,
            "text": self.text,
            "effective_date": self.effective_date,
            "source_url": self.source_url,
        }


def parse_title_page(html: str) -> List[Tuple[int, str, List[Tuple[int, str, str]]]]:
    """Parse a title page to extract titles and their chapters.

    Parameters
    ----------
    html: str
        The HTML content of the titles page.

    Returns
    -------
    list of tuples
        Each tuple contains ``(title_num, title_name, chapters)`` where
        ``chapters`` is a list of tuples ``(chapter_num, chapter_name, chapter_id)``.
        ``chapter_id`` is the query parameter for ``chapter.aspx?id=...``.
    """
    soup = BeautifulSoup(html, "html.parser")
    result = []
    for span_title in soup.find_all("span", id="title"):
        title_text = span_title.get_text(strip=True)
        m = re.match(r"TITLE\s+([IVXLCDM]+)\s+(.*)", title_text, re.I)
        if not m:
            continue
        roman = m.group(1)
        title_name = m.group(2).strip()
        title_num = roman_to_int(roman)
        # The list of chapters follows as the next <ul>
        ul = span_title.find_next("ul")
        chapters: List[Tuple[int, str, str]] = []
        if ul is not None:
            for a in ul.find_all("a", class_=lambda c: c in ("chapter", "subchapter")):
                href = a.get("href")
                # only process anchors with a chapter id in query string
                if href and "id=" in href:
                    chapter_id = href.split("id=")[-1]
                    text = a.get_text(" ", strip=True)
                    # Remove multiple spaces and parentheses
                    text_clean = re.sub(r"\s+", " ", text).strip()
                    # Example formats:
                    #   "CHAPTER 1 BOUNDARIES"
                    #   "CHAPTER 13A ADMINISTRATIVE REGULATIONS (Superseded)"
                    #   "Subchapter 1. General Provisions"
                    chapter_num = 0
                    chapter_name = ""
                    if text_clean.lower().startswith("chapter"):
                        m2 = re.match(r"CHAPTER\s+([\d]+)([A-Z]*)\s+(.*)", text_clean, re.I)
                        if m2:
                            chapter_num = int(m2.group(1))
                            # group2 is any trailing letter (A, B, etc.) which we ignore for numbering
                            chapter_name = m2.group(3).strip()
                    elif text_clean.lower().startswith("subchapter"):
                        # Format: "Subchapter 1. Name"
                        m3 = re.match(r"Subchapter\s+([\d]+)\.\s*(.*)", text_clean, re.I)
                        if m3:
                            chapter_num = int(m3.group(1))
                            chapter_name = m3.group(2).strip()
                    if chapter_num > 0:
                        chapters.append((chapter_num, chapter_name, chapter_id))
        result.append((title_num, title_name, chapters))
    return result


def parse_chapter_page(html: str) -> List[Tuple[str, str, str]]:
    """Parse a chapter page to extract section links and basic info.

    Parameters
    ----------
    html: str
        The HTML content of a chapter page.

    Returns
    -------
    list of tuples
        Each tuple contains ``(section_num_token, catchline, section_id)`` where
        ``section_num_token`` is the section code as displayed on the list (e.g., ".010"),
        ``catchline`` is the heading, and ``section_id`` is the query parameter for
        ``statute.aspx?id=...``.
    """
    soup = BeautifulSoup(html, "html.parser")
    sections: List[Tuple[str, str, str]] = []
    for a in soup.find_all("a", class_="statute"):
        href = a.get("href")
        if not href or "id=" not in href:
            continue
        section_id = href.split("id=")[-1]
        text = a.get_text(" ", strip=True)
        text_clean = re.sub(r"\s+", " ", text).strip()
        # Split the first token (the section code) from the remainder
        parts = text_clean.split(" ", 1)
        if not parts:
            continue
        section_num_token = parts[0]
        catchline = parts[1].strip() if len(parts) > 1 else ""
        sections.append((section_num_token, catchline, section_id))
    return sections



def parse_section_pdf(content: bytes) -> Tuple[str, str, str, Optional[str]]:
    """Parse a section PDF into its components.

    Parameters
    ----------
    content: bytes
        The binary PDF response body.

    Returns
    -------
    tuple
        ``(section_full_code, catchline, body_text, effective_date)``
    """
    try:
        # pdfminer needs a file‑like object; wrap raw bytes with BytesIO
        text = pdf_extract_text(io.BytesIO(content)) or ""
    except PDFSyntaxError as exc:
        logger.error("Failed to parse PDF: %s", exc)
        return "", "", "", None

    # Normalise newlines and remove empty lines
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return "", "", "", None

    # First line: section code + catchline
    first = lines[0]
    m = re.match(r"\s*([^\s]+)\s+(.*)", first)
    if not m:
        return "", "", "", None
    section_full = m.group(1).strip()
    catchline = m.group(2).strip()

    body_lines: List[str] = []
    effective_date: Optional[str] = None
    for ln in lines[1:]:
        low = ln.strip().lower()
        if low.startswith("history:") or low.startswith("compiler's notes") or low.startswith("compiler\u2019s notes"):
            break
        if low.startswith("effective:"):
            date_part = ln.split(":", 1)[1].strip()
            try:
                dt = datetime.strptime(date_part, "%B %d, %Y")
                effective_date = dt.strftime("%Y-%m-%d")
            except Exception:
                effective_date = None
            break
        body_lines.append(ln)

    body_text = "\n".join(body_lines).strip()
    return section_full, catchline, body_text, effective_date


def chunk_text(text: str, chunk_size_words: int = 600, overlap_words: int = 100) -> List[str]:
    """Split long text into overlapping chunks.

    Parameters
    ----------
    text: str
        The full text to split.
    chunk_size_words: int
        Number of words per chunk.  Defaults to 600.
    overlap_words: int
        Number of words to overlap between consecutive chunks.  Defaults to 100.

    Returns
    -------
    list of str
        A list of chunked texts.  If the original text is shorter than
        ``chunk_size_words``, a single element list containing the
        original text is returned.
    """
    words = text.split()
    if len(words) <= chunk_size_words:
        return [text]
    chunks = []
    start = 0
    while start < len(words):
        end = start + chunk_size_words
        chunk_words = words[start:end]
        chunks.append(" ".join(chunk_words))
        if end >= len(words):
            break
        start = end - overlap_words
    return chunks


def scrape_title(session: RateLimitedSession, title_num: int, title_name: str, chapters: List[Tuple[int, str, str]], *, output_dir: str = ".") -> None:
    """Scrape a single title and write its sections to a JSON Lines file.

    Parameters
    ----------
    session: RateLimitedSession
        The session used for HTTP requests.
    title_num: int
        Numeric identifier for the title.
    title_name: str
        Name of the title.
    chapters: list of tuples
        List of ``(chapter_num, chapter_name, chapter_id)`` for this title.
    output_dir: str, optional
        Directory where the ``title_<num>.jsonl`` file will be written.
    """
    filename = os.path.join(output_dir, f"title_{title_num}.jsonl")
    os.makedirs(output_dir, exist_ok=True)
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(filename, "w", encoding="utf-8") as f_out:
        # Use tqdm to show progress over chapters
        for chapter_num, chapter_name, chapter_id in tqdm(
            chapters, desc=f"Title {title_num} chapters", unit="chapter"
        ):
            chapter_url = f"{BASE_URL}chapter.aspx?id={chapter_id}"
            try:
                resp = session.fetch(chapter_url)
            except Exception as exc:
                logger.error(
                    "Failed to fetch chapter %s (Title %d, Chapter %d): %s",
                    chapter_url,
                    title_num,
                    chapter_num,
                    exc,
                )
                continue
            sections = parse_chapter_page(resp.text)
            # Progress bar for sections
            for section_num_token, catchline, section_id in tqdm(
                sections,
                desc=f"Title {title_num} Ch {chapter_num}",
                unit="section",
                leave=False,
            ):
                section_url = f"{BASE_URL}statute.aspx?id={section_id}"
                try:
                    sec_resp = session.fetch(section_url, stream=True)
                except Exception as exc:
                    logger.error(
                        "Failed to fetch section %s: %s", section_url, exc
                    )
                    continue
                # Cache raw PDF content
                cache_path = os.path.join(CACHE_DIR, f"{section_id}.pdf")
                try:
                    with open(cache_path, "wb") as fh:
                        for chunk in sec_resp.iter_content(chunk_size=8192):
                            fh.write(chunk)
                except Exception as exc:
                    logger.warning("Could not save cache for %s: %s", section_id, exc)
                try:
                    # We already have the content in memory because iter_content consumed it.
                    # Re-read the file to parse via PDF miner.
                    with open(cache_path, "rb") as fh:
                        pdf_bytes = fh.read()
                    section_full, pdf_catchline, body_text, effective_date = parse_section_pdf(
                        pdf_bytes
                    )
                except Exception as exc:
                    logger.error(
                        "Error parsing section %s (ID %s): %s",
                        section_url,
                        section_id,
                        exc,
                    )
                    continue
                # Fallback to catchline from chapter listing if PDF didn't yield one
                if not pdf_catchline:
                    pdf_catchline = catchline
                # Determine section number (.010) from the full code (e.g., 1.010)
                section_number = ""
                if section_full and "." in section_full:
                    section_number = "." + section_full.split(".", 1)[1]
                else:
                    # If we can't parse the full code, use the token from the chapter page
                    section_number = section_num_token
                meta = SectionMeta(
                    title_num=title_num,
                    title_name=title_name,
                    chapter_num=chapter_num,
                    chapter_name=chapter_name,
                    section_num=section_number,
                    catchline=pdf_catchline,
                    effective_date=effective_date,
                    text=body_text,
                    source_url=section_url,
                )
                # Optionally split long texts into chunks
                chunks = chunk_text(body_text) if len(body_text) > 8000 else [body_text]
                for idx, chunk in enumerate(chunks):
                    meta.text = chunk
                    record = meta.to_json(meta.section_num, None if len(chunks) == 1 else idx)
                    f_out.write(json.dumps(record, ensure_ascii=False) + "\n")


def main(argv: Optional[List[str]] = None) -> None:
    """Entry point for the crawler.

    Parameters
    ----------
    argv: list of str, optional
        Optional list of command line arguments.  When ``None``, the
        arguments are taken from ``sys.argv``.
    """
    parser = argparse.ArgumentParser(
        description="Scrape Kentucky Revised Statutes into JSONL files"
    )
    parser.add_argument(
        "--title_start",
        type=int,
        default=1,
        help="First title number to scrape (default: 1)",
    )
    parser.add_argument(
        "--title_end",
        type=int,
        default=13,
        help="Last title number to scrape inclusive (default: 13)",
    )
    parser.add_argument(
        "--title",
        type=int,
        help="Scrape a single title (overrides --title_start/--title_end)",
    )
    parser.add_argument(
        "--output_dir",
        type=str,
        default=".",
        help="Directory to write output JSONL files",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # Check robots.txt before proceeding
    if not check_robots_allowed():
        print(
            "Scraping of the Kentucky Revised Statutes is disallowed by robots.txt."
            "\nPlease request bulk access from the site administrators."
        )
        return
    # Determine which titles to scrape
    if args.title is not None:
        title_range = [args.title]
    else:
        title_range = list(range(args.title_start, args.title_end + 1))
    # Fetch the title page once
    session = RateLimitedSession()
    title_url = f"{BASE_URL}"
    try:
        resp = session.fetch(title_url)
    except Exception as exc:
        logger.error("Failed to fetch titles page: %s", exc)
        return
    titles_info = parse_title_page(resp.text)
    # Build a map from title number to its chapters and name
    title_map = {info[0]: (info[1], info[2]) for info in titles_info}
    for tnum in title_range:
        if tnum not in title_map:
            logger.warning("Title %d not found on the titles page", tnum)
            continue
        tname, chapters = title_map[tnum]
        logger.info("Scraping Title %d: %s", tnum, tname)
        scrape_title(session, tnum, tname, chapters, output_dir=args.output_dir)


if __name__ == "__main__":
    main()


"""
README
------

This crawler requires Python 3.11 or later.  Follow these steps to
install dependencies, run the crawler and inspect the output:

1. **Set up a virtual environment** (optional but recommended)::

       python -m venv .venv
       source .venv/bin/activate

2. **Install the required packages**::

       pip install -r requirements.txt

3. **Run the crawler** to scrape a specific title or a range of titles.
   To scrape Title 1 only::

       python krs_crawler.py --title 1

   To scrape all titles (the default range covers all 13 titles)::

       python krs_crawler.py

   To scrape Titles 2 through 4::

       python krs_crawler.py --title_start 2 --title_end 4

4. **Outputs**:  Each title produces a file named ``title_<num>.jsonl``
   in the chosen output directory (default current directory).  The
   JSON Lines files contain one object per statute section (or chunk if
   split) with fields matching the specification.  PDF responses are
   cached into the ``html_cache`` directory under the working
   directory.  Depending on the size of the statutes, expect tens to
   hundreds of kilobytes per file.

"""