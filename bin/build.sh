#!/bin/sh

set -eu

# 1. Get the absolute script directory
SCRIPTPATH=$(cd "$(dirname "$0")" && pwd)

# 2. Change to the project root
cd "$SCRIPTPATH/.." || exit 1

# 3. Validate the tag argument
if [ -z "${1:-}" ]; then
    echo "Error: No tag version provided. Usage: ./build.sh <version>"
    exit 1
fi

# 4. Define variables
IMAGE="registry.mss.io/carvet-backend"
TAG="$1"
SIGNING_KEY="hashivault://mss-registry"

# 5. Build and push Docker image
docker buildx build \
    --platform linux/amd64 \
    --tag "$IMAGE:$TAG" \
    --push .

# 6. Retrieve the image digest
echo "Retrieving image digest..."
DIGEST=$(crane digest "$IMAGE:$TAG")

echo "Image digest: $DIGEST"

# 7. Sign the image using Vault Transit
echo "Signing image..."
cosign sign --yes \
    --key "$SIGNING_KEY" \
    "$IMAGE@$DIGEST"

echo "Image successfully built, pushed, and signed."
