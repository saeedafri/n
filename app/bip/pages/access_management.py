"""/access-management: the app's own page (app/pages/access_management.py) in the BIP shell; its role checks gate it."""
from bip import legacy, ui

ui.page_title("Access management")
legacy.run("access_management")
