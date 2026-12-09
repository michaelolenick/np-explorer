#!/bin/sh
# Empty the page cache at once (after a privacy removal, or a bad page was cached). Run ON production.
sudo find /var/cache/nginx/furp -type f -delete && echo "page cache emptied"
