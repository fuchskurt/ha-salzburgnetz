import logging

pytest_plugins = ["pytest_homeassistant_custom_component"]

# The test recorder logs every SQL statement; with years of hours that takes minutes.
logging.disable(logging.INFO)
