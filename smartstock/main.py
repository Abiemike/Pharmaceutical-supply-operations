from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from smartstock import web
from smartstock.database import Base, SessionLocal, engine
from smartstock.models import Role
from smartstock.routers import auth, catalog, inventory


@asynccontextmanager
async def lifespan(_app: FastAPI):
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        for role_name in ("admin", "viewer"):
            if db.scalar(select(Role.id).where(Role.name == role_name)) is None:
                db.add(Role(name=role_name))
        db.commit()
    yield


app = FastAPI(
    title="SmartStock API",
    version="0.1.0",
    description="Pharmaceutical supply-chain management API foundation.",
    lifespan=lifespan,
)
app.mount(
    "/static",
    StaticFiles(directory=Path(__file__).parent / "static"),
    name="static",
)
app.include_router(auth.router)
app.include_router(catalog.router)
app.include_router(inventory.router)
app.include_router(web.router)


@app.get("/health", tags=["system"])
def health() -> dict[str, str]:
    return {"status": "ok"}
