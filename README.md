# CODETOBER 2026

Independent projects, organized by the October day of their earliest available commit.
Each `DAY-NN` folder may contain one or more standalone projects; the original project
directories and their own instructions remain intact inside.

## Projects by day

| Folder | Projects |
|---|---|
| [DAY-04](DAY-04/) | EMIT, PARSE, TRANSFORM, VALIDATE |
| [DAY-05](DAY-05/) | SHIP |
| [DAY-07](DAY-07/) | LAKE, MEASURE |
| [DAY-08](DAY-08/) | VISION |
| [DAY-09](DAY-09/) | INGEST |
| [DAY-10](DAY-10/) | INFER, RENDER |
| [DAY-12](DAY-12/) | ELT |
| [DAY-21](DAY-21/) | CONSOLE, FEATURE, FORECAST, LEARN, QUERY, RECOMMEND, RETRIEVE, SERVE |

## Running a project

Open the project's directory inside its day folder and follow its README or setup
instructions. For Docker Compose projects, the usual start is:

```powershell
cd DAY-NN/PROJECT
Copy-Item .env.example .env
docker compose up --build
```

Replace any `CHANGE_ME` values in `.env` before starting. Not every project uses
Docker Compose; each project README describes its supported setup and any prerequisites.

## Repository layout

```text
DAY-NN/
  PROJECT/
    README.md
    ...
README.md
```

The root README is the common index. Project-specific run instructions, decisions,
tests, and supporting documentation stay with each project.
