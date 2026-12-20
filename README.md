# CODETOBER 2026

One project per Codetober prompt. Each folder is named `DAYNN-PROMPT`, using the prompt's
official day number, and is a standalone project. Missing days have not been built.

## Projects

| Day | Prompt |
|---|---|
| 01 | [INGEST](DAY01-INGEST/) |
| 03 | [TRANSFORM](DAY03-TRANSFORM/) |
| 04 | [ELT](DAY04-ELT/) |
| 06 | [QUERY](DAY06-QUERY/) |
| 08 | [LAKE](DAY08-LAKE/) |
| 11 | [EMIT](DAY11-EMIT/) |
| 12 | [SERVE](DAY12-SERVE/) |
| 14 | [CONSOLE](DAY14-CONSOLE/) |
| 15 | [RENDER](DAY15-RENDER/) |
| 16 | [MEASURE](DAY16-MEASURE/) |
| 17 | [INFER](DAY17-INFER/) |
| 18 | [LEARN](DAY18-LEARN/) |
| 19 | [FEATURE](DAY19-FEATURE/) |
| 20 | [RECOMMEND](DAY20-RECOMMEND/) |
| 21 | [PARSE](DAY21-PARSE/) |
| 22 | [VISION](DAY22-VISION/) |
| 23 | [FORECAST](DAY23-FORECAST/) |
| 27 | [RETRIEVE](DAY27-RETRIEVE/) |
| 28 | [VALIDATE](DAY28-VALIDATE/) |
| 30 | [SHIP](DAY30-SHIP/) |

## Running a project

Open the project's folder and follow its README or setup instructions. For Docker Compose
projects, the usual start is:

```powershell
cd DAYNN-PROMPT
Copy-Item .env.example .env
docker compose up --build
```

Replace any `CHANGE_ME` values in `.env` before starting. Not every project uses
Docker Compose; each project's own files describe its supported setup and any prerequisites.
