import os

# Test modules point BIOQUEST_DATABASE_URL at different temporary databases; a job process started by one module
# would keep the first one. Run jobs inline here; tests/test_jobs.py covers the child-process path.
os.environ.setdefault("BIOQUEST_JOBS_IN_SUBPROCESS", "false")
