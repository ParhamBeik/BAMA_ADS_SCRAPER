# December 2026 analysis

These scripts produce the December 2026 results of the report "Price Ranges, Calibration and Drift Monitoring in a Live Used-Car Market Pipeline". An AI coding assistant wrote and ran them at my direction. No listing data is published here: the two result files hold only totals per model or per week.

| File | Result in the report |
| --- | --- |
| `replay_live_models.py`, `.out`, `replay_fig.py` | Every kept live price model, replayed on the listings of its first three days |
| `compare_with_peers.py` | Corrected model against the plain range of similar cars |
| `export_rows.py` | Read-only export with hashed listing codes, the input of the rolling test |
| `replay_october_model.py` | The model of 4 October, replayed week by week over its eight weeks in use |
| `rolling_test.py`, `rolling_test.json`, `rolling_fig.py` | 15 weekly models, 60,918 later listings, against the peer range with and without the same width adjustment |

`replay_live_models.py`, `replay_october_model.py`, `compare_with_peers.py` and `export_rows.py` run inside the Django shell of the ML container and set the database to read-only. `rolling_test.py` runs anywhere. Its input is the text after `DATA` in the output of `export_rows.py`, base64-decoded:

    python rolling_test.py rows.json.gz rolling_test.json

Known limits: the rolling test uses the last stored price of each car, and the method was chosen after these weeks had been seen.
