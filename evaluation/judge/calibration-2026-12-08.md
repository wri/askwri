# Metadata judge calibration

Error budget 10.0% of promoted documents with at least one wrong extracted field; a threshold needs >= 20 cleared calibration documents to be recommended.

## cloudflare/clef-flash

- Calibration documents: 140 (18 with a human correction; no verdict on 0)
- Enough labels (>= 30 wrong docs): NO
- Recommended threshold: 0.5 (clears 93.6%, error 9.2%)
- Backlog forecast: would promote 470 of 517 backlog documents (90.9%); 517 of 517 judged
- Stop rule (>= 20.0% of backlog): PASS

| T | cleared | clearance | errors | error rate |
|---|---|---|---|---|
| 0.50 | 131 | 93.6% | 12 | 9.2% |
| 0.55 | 129 | 92.1% | 11 | 8.5% |
| 0.60 | 128 | 91.4% | 10 | 7.8% |
| 0.65 | 123 | 87.9% | 9 | 7.3% |
| 0.70 | 118 | 84.3% | 9 | 7.6% |
| 0.75 | 106 | 75.7% | 7 | 6.6% |
| 0.80 | 95 | 67.9% | 5 | 5.3% |
| 0.85 | 75 | 53.6% | 3 | 4.0% |
| 0.90 | 40 | 28.6% | 0 | 0.0% |
| 0.95 | 0 | 0.0% | 0 | — |

| field | bucket | n | wrong |
|---|---|---|---|
| authors | 0.1-0.2 | 1 | 0 |
| authors | 0.2-0.3 | 1 | 1 |
| authors | 0.3-0.4 | 2 | 1 |
| authors | 0.4-0.5 | 3 | 1 |
| authors | 0.5-0.6 | 3 | 2 |
| authors | 0.6-0.7 | 10 | 1 |
| authors | 0.7-0.8 | 21 | 3 |
| authors | 0.8-0.9 | 52 | 4 |
| authors | 0.9-1.0 | 47 | 1 |
| doi | 0.0-0.1 | 2 | 2 |
| doi | 0.8-0.9 | 2 | 0 |
| doi | 0.9-1.0 | 136 | 2 |
| title | 0.7-0.8 | 1 | 0 |
| title | 0.8-0.9 | 8 | 0 |
| title | 0.9-1.0 | 131 | 1 |
| title_en | 0.4-0.5 | 1 | 0 |
| title_en | 0.6-0.7 | 1 | 1 |
| title_en | 0.7-0.8 | 2 | 2 |
| title_en | 0.8-0.9 | 1 | 0 |
| title_en | 0.9-1.0 | 135 | 1 |

