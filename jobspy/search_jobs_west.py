# <------ IT Support ------->

# import csv
# import pandas as pd
# import time
# from jobspy import scrape_jobs



# search_terms = [
#     "Entry Level Help Desk",
#     "Entry Level Technical Support",
#     "IT Support Specialist",
#     "Junior IT Administrator",
#     "Desktop Support",
#     "QA Tester",
#     "Entry Level IT"
# ]



# print(f"Starting scrape for {len(locations)} locations and {len(search_terms)} terms...\n")

# # 3. Nested Loop: Iterate through Locations first, then Terms
# for loc in locations:
#     print(f"--- Processing Location: {loc} ---")
    
#     for term in search_terms:
#         print(f"  > Scraping: '{term}' in '{loc}'")
        
#         try:
#             jobs = scrape_jobs(
#                 site_name=["indeed", "linkedin", "zip_recruiter", "glassdoor", "google"],
#                 search_term=term,
#                 google_search_term=f"{term} jobs near {loc} since yesterday",
#                 location=loc,
#                 results_wanted=results_per_term,
#                 hours_old=hours_old,
#                 country_indeed='USA',
#                 # linkedin_fetch_description=True 
#             )
            
#             # Tag the data so you know which city/term found it
#             jobs['search_city'] = loc
#             jobs['search_keyword'] = term
            
#             all_jobs_list.append(jobs)
#             print(f"    Found {len(jobs)} jobs")
            
#             # IMPORTANT: Pause for 5 seconds to avoid getting blocked
#             time.sleep(5)
            
#         except Exception as e:
#             print(f"    Error scraping {term} in {loc}: {e}")

# # 4. Combine and Clean
# if all_jobs_list:
#     combined_jobs = pd.concat(all_jobs_list, ignore_index=True)
    
#     # Deduplicate: A remote job might appear in searches for both Seattle and SF.
#     # We keep the first occurrence.
#     combined_jobs.drop_duplicates(subset=['job_url'], keep='first', inplace=True)
    
#     print(f"\nTotal unique jobs found: {len(combined_jobs)}")
    
#     # Save to CSV
#     filename = "multi_city_it_jobs.csv"
#     combined_jobs.to_csv(filename, quoting=csv.QUOTE_NONNUMERIC, escapechar="\\", index=False)
#     print(f"Saved results to {filename}")
# else:
#     print("No jobs found.")

import csv
import os
from datetime import datetime
from pathlib import Path

import pandas as pd
from jobspy import scrape_jobs

# All outputs go into scraped jobs/results/YYYY_MM/YYYY_MM_DD/ next to this script
default_out = Path(__file__).parent / "scraped jobs" / "results" / datetime.now().strftime("%Y_%m") / datetime.now().strftime("%Y_%m_%d")
OUTPUT_DIR = Path(os.environ.get("JOBSPY_RESULTS_DIR", default_out))
os.makedirs(OUTPUT_DIR, exist_ok=True)

# 1. Define Locations and Search Terms (Seattle is covered by search_jobs_seattle.py)
locations = [
    "San Francisco, CA",
    "Los Angeles, CA",
    "Portland, OR",
    "Phoenix, AZ",
    "Denver, CO",
    "Austin, TX",
]

# Canonical high-yield terms (~35) so all 6 non-Seattle cities finish well within the deadline.
search_terms = [
    # Early Career / SWE / Security
    "New Grad Software Engineer",
    "Associate Software Engineer",
    "Junior Software Engineer",
    "Software Engineer I",
    "Full Stack Engineer",
    "Backend Engineer",
    "Platform Engineer",
    "AI Engineer",
    "Junior Security Engineer",
    "Security Engineer",
    "Cybersecurity Analyst",

    # Data / BI / Analytics
    "Data Engineer",
    "Analytics Engineer",
    "Data Analyst",
    "Business Analyst",
    "Business Intelligence Analyst",
    "BI Engineer",
    "Data Scientist",
    "Product Analyst",
    "Financial Analyst",
    "Quantitative Analyst",
    "Operations Analyst",
    "Marketing Data Analyst",
    "Pricing Analyst",
    "Risk Analyst",
    "Revenue Operations Analyst",
    "Associate Analyst",

    # PM / Ops / Pivot
    "Associate Product Manager",
    "Product Operations Analyst",
    "Business Operations Associate",
    "Forward Deployed Engineer",
    "Solutions Engineer",
    "Implementation Engineer",
    "Technical Account Manager",
    "Technical Support Engineer",
    "QA Engineer",
]

def flush_jobs_to_csv(jobs_list: list[pd.DataFrame], output_path: Path) -> int:
    """Atomically write collected job dataframes to CSV with deduplication."""
    if not jobs_list:
        return 0
    combined = pd.concat(jobs_list, ignore_index=True)
    combined.drop_duplicates(subset=["job_url"], keep="first", inplace=True)
    if "title" in combined.columns:
        combined.sort_values(
            by="title",
            key=lambda col: col.astype(str).str.lower(),
            ascending=True,
            na_position="last",
            inplace=True,
        )
    tmp_path = output_path.with_suffix(".tmp")
    combined.to_csv(
        tmp_path,
        quoting=csv.QUOTE_NONNUMERIC,
        escapechar="\\",
        index=False,
    )
    tmp_path.replace(output_path)
    return len(combined)


if __name__ == "__main__":
    output_path = OUTPUT_DIR / "west_coast_jobs.csv"
    all_jobs_list = []
    had_errors = False

    print(f"Starting scrape for {len(locations)} locations × {len(search_terms)} terms...\n")

    for loc in locations:
        print(f"--- {loc} ---")
        for term in search_terms:
            print(f"  > Scraping: '{term}' in '{loc}'")
            try:
                jobs = scrape_jobs(
                    site_name=[
                        "indeed",
                        "linkedin",
                    ],
                    search_term=term,
                    location=loc,
                    country_indeed="USA",
                    results_wanted=50,
                    hours_old=48,
                    linkedin_fetch_description=False,
                )
                if jobs.attrs.get("scrape_errors"):
                    had_errors = True
                if not jobs.empty:
                    jobs["search_keyword"] = term
                    jobs["search_city"] = loc
                    all_jobs_list.append(jobs)
                    total_unique = flush_jobs_to_csv(all_jobs_list, output_path)
                    print(f"    Found {len(jobs)} jobs ({total_unique} unique saved)")
                else:
                    print("    Found 0 jobs")
            except Exception as e:
                had_errors = True
                print(f"    Error scraping {term} in {loc}: {e}")

    if all_jobs_list:
        total_unique = flush_jobs_to_csv(all_jobs_list, output_path)
        print(f"\nTotal unique jobs: {total_unique}")
        print(f"Saved to {output_path}")
    else:
        print("No jobs found.")

    if had_errors:
        print("Some queries failed; any collected partial results were retained.")
        if not all_jobs_list:
            raise SystemExit(1)
