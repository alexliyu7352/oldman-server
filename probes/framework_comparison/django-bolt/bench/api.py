import os

from django_bolt import BoltAPI
from django_bolt.responses import PlainText

api = BoltAPI()
if os.environ.get("BENCH_SYNC"):
    @api.get("/")
    def index():
        return PlainText("")

    @api.get("/user/{id}")
    def get_user(id: str):
        return PlainText(id)

    @api.post("/user", status_code=200)
    def create_user():
        return PlainText("")
else:
    @api.get("/")
    async def index():
        return PlainText("")

    @api.get("/user/{id}")
    async def get_user(id: str):
        return PlainText(id)

    @api.post("/user", status_code=200)
    async def create_user():
        return PlainText("")
