# Onspot Poller Stub - downloads and runs the full poller
:local appUrl "{{ base_url }}"
:local pollKey "{{ poll_key }}"

# Download the full poller script
/tool fetch url="$appUrl/setup/poller-full/$pollKey.rsc" mode=https check-certificate=no dst-path=onspot-full.rsc

:delay 1

# Import and run it directly from the file
/import file-name=onspot-full.rsc

# Clean up
/file remove onspot-full.rsc