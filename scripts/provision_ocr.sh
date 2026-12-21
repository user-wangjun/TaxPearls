#!/bin/sh
# Build an immutable, offline OCR runtime from the server's existing Python 3.11 installation.
set -eu
: "${TAXPEARLS_OCR_VOLUME:?set a new versioned Docker volume name}"
: "${TAXPEARLS_IMAGE_TAG:?set the application image tag}"
runtime=${1:-/opt/taxpearls-ocr}
image=taxpearls:$TAXPEARLS_IMAGE_TAG
test -x "$runtime/env/bin/python"
test -d "$runtime/python"
docker image inspect "$image" >/dev/null
if docker volume inspect "$TAXPEARLS_OCR_VOLUME" >/dev/null 2>&1; then
    echo 'Refusing to overwrite an existing runtime volume' >&2
    exit 1
fi
docker volume create "$TAXPEARLS_OCR_VOLUME" >/dev/null
docker run --rm --network none --user 0 --read-only \
    -v "$runtime:/input:ro" -v "$TAXPEARLS_OCR_VOLUME:/target" "$image" \
    sh -ec 'test -z "$(ls -A /target)"
        cp -a /input/env /input/python /target/
        chmod -R a+rX /target/env /target/python'
# Validate the non-root user, mount paths and CPU models before enabling Compose.
docker run --rm --network none --read-only \
    -v "$TAXPEARLS_OCR_VOLUME:/opt/taxpearls-ocr:ro" -w /app/prototype/ocr "$image" \
    /opt/taxpearls-ocr/env/bin/python -E -B -X utf8 -c '
from main import Reader
from digits import session
from joint_amounts import model, cross_read
from auto_fields import Automatic
import numpy as np
t = Automatic(Reader())
t.reader.load()
session()
model()
crop = np.full((20, 60), 255, np.uint8)
t.chinese([crop])
cross_read(t, {0: crop})
print("Local OCR runtime ready")
'
