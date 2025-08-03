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

   To scrape all titles (the default range covers all 51 titles)::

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
