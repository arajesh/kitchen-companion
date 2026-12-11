#!/bin/sh
# Download stock photos for the photo frame and demo mode.
# The repo itself is text-only; images are fetched during setup.
set -eu
cd "$(dirname "$0")/.."
mkdir -p app/photos app/demo-photos
for seed in 3 7 12 21 33; do
  curl -fsSL -o "app/demo-photos/demo-$seed.jpg" \
    "https://picsum.photos/seed/kitchen-demo-$seed/700/1000"
  cp "app/demo-photos/demo-$seed.jpg" "app/photos/demo-$seed.jpg"
  echo "fetched demo-$seed.jpg"
done
echo "Stock photos ready. Replace app/photos/ with your own any time."
