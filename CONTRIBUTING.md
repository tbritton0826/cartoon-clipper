# Contributing

Bug reports and pull requests are welcome. Before opening a pull request:

1. Keep runtime media, WAV references, logs, and generated output out of commits.
2. Run `bash -n Scripts/*.sh`.
3. Run `python -m py_compile UI/app.py`.
4. Run `python -m unittest discover -s Tests -v`.
5. Build the image with `docker compose build` when Docker is available.
6. Describe the behavior change and how it was tested.
