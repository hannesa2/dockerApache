# Private document index

This tool reads the ownCloud `privateDok` directory and writes only to a separate
directory. It never creates, renames, or modifies files below the source.

Default paths:

```text
source: /daten/beelink-runtime/rootfs/daten/owncloud/data/hannes/files/privateDok
output: /daten/beelink-runtime/rootfs/daten/document-index/hannes
```

Run it directly on the Beelink:

```bash
sudo apt install ocrmypdf tesseract-ocr tesseract-ocr-deu \
  poppler-utils pandoc
sudo python3 document-index/index-documents.py
```

The output contains a private SQLite FTS5 index only. OCR PDFs and temporary
conversion files are deleted after their text has been extracted. Re-running
the command processes only changed files; use `--force` for a full rebuild.
After a successful run, entries outside the current source are removed from
the index. An interrupted run may leave an older index unchanged.

To test a different source or destination without touching production data:

```bash
python3 document-index/index-documents.py \
  --source /path/to/test-files \
  --output /tmp/document-index-test
```
