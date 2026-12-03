from fastapi import FastAPI

app = FastAPI(title="Therapy Session Explorer")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "session-api", "mode": "scaffold"}
