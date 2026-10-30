#!/bin/bash

set -Eeuo pipefail

if docker ps -a --format '{{.Names}}' | grep -Fxq cartoon-clipper; then
  docker stop cartoon-clipper >/dev/null
  echo "Cartoon Clipper stopped."
else
  echo "Cartoon Clipper container was not found."
fi
