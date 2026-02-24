# OddsPortal Parser (`parser.py`)

Python script to export OddsPortal match results to CSV.

Supported modes:
- single tournament by URL
- all seasons of one tournament (`--all-years`)
- bulk football scraping (`--all-football`)
- bulk hockey scraping (`--all-hockey`)

## Output CSV schema

Columns:
- `sport`
- `country`
- `tournament`
- `tournament_url`
- `season`
- `date`
- `team_1`
- `team_2`
- `odd_team_1_win`
- `odd_team_2_win`
- `winner`

## Requirements

- Python 3.10+
- Playwright Chromium browser

Install:

```bash
pip install requests playwright
python -m playwright install chromium
```

Windows:

```powershell
py -m pip install requests playwright
py -m playwright install chromium
```

## Basic usage

Single tournament:

```powershell
py parser.py --url "https://www.oddsportal.com/football/africa/africa-cup-of-nations-2025/results/" --output afcon_2025.csv
```

All seasons for one tournament:

```powershell
py parser.py --url "https://www.oddsportal.com/football/africa/africa-cup-of-nations-2025/results/" --all-years --output afcon_all_years.csv
```

## Bulk football mode

Major football tournaments:

```powershell
py parser.py --all-football --output football_all.csv
```

All seasons in bulk football mode:

```powershell
py parser.py --all-football --all-years --output football_all_years.csv
```

Examples with filters:

```powershell
py parser.py --all-football --countries england,spain,italy --major-per-country 0 --output football_top3.csv
```

```powershell
py parser.py --all-football --include-slug-regex "premier|champions|laliga|bundesliga|serie-a|ligue-1|europa|libertadores" --output top_named_tournaments.csv
```

Football-related flags:
- `--countries` comma-separated country slugs
- `--major-per-country` max tournaments per country (`0` means no limit)
- `--max-tournaments` total tournament limit (`0` means no limit)
- `--include-nonmajor` include non-major football tournaments
- `--include-slug-regex` keep tournaments by slug regex
- `--exclude-slug-regex` skip tournaments by slug regex

## Bulk hockey mode

All hockey tournaments:

```powershell
py parser.py --all-hockey --major-per-country 0 --output hockey_all.csv
```

All seasons in bulk hockey mode:

```powershell
py parser.py --all-hockey --all-years --major-per-country 0 --output hockey_all_years.csv
```

## Common flags

- `--headful` run browser in headed mode
- `--timeout-ms` page load timeout
- `--max-pages` max pagination pages per tournament
- `--output` output CSV path

## Notes

- The parser depends on OddsPortal internal responses (including encrypted payloads). Site changes can break parsing.
- Bulk modes can run for many hours, especially with `--all-years`.
- Check site Terms of Service before large-scale data collection.

