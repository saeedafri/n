"""/retailers: Retailer manager, the app's own page in the BIP shell; its access list gates it."""
from bip import legacy, ui

ui.page_title("Retailers")
legacy.run("retailer_adding")
