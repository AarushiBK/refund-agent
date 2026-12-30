# Load the app once, so a crashed worker is replaced in about a second. The saved
# files survive that, even on Render's free plan, because the machine doesn't restart.
preload_app = True
