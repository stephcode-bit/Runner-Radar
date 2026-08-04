"""
Local dev server — replicates Vercel's routing so you can run the whole PWA
locally exactly as it deploys:

    pip install -r requirements.txt uvicorn
    AVE_API_KEY=xxxx python dev.py      # live data
    python dev.py                       # demo data (no key)

Then open http://127.0.0.1:8000

Serves /public as static (like Vercel does) and forwards /api/* to the FastAPI
app in api/index.py (matching the vercel.json rewrite). Not used in production.
"""
import uvicorn
from starlette.staticfiles import StaticFiles
from api.index import app as api_app

static = StaticFiles(directory="public", html=True)


async def app(scope, receive, send):
    if scope.get("type") == "http" and scope.get("path", "").startswith("/api"):
        await api_app(scope, receive, send)
    else:
        await static(scope, receive, send)


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
