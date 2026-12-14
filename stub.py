from fastapi import FastAPI


app = FastAPI(title="Stub Tool")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/invoke")
def invoke():
    return {"tool": "stub", "status": "ok"}
