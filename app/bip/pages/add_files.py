"""/add-files: Add files (Company Filings File Manager), the app's own page in the BIP shell."""
from bip import legacy, ui

ui.page_title("Add files")
legacy.run("company_filings_add_files")
