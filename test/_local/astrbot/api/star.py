"""astrbot.api.star 桩：Context / Star / register。"""


class Context:
    def __init__(self):
        self.web_routes = {}
        self.db = None
        self.astrbot_config = {}

    def get_db(self):
        return self.db

    def get_config(self, umo=None):
        return self.astrbot_config

    def register_web_api(self, route, view_handler, methods, route_name=None):
        for method in methods or []:
            self.web_routes[(route, str(method).upper())] = (view_handler, route_name)


class Star:
    def __init__(self, context=None):
        self.context = context


def register(*args, **kwargs):
    def deco(cls):
        cls._register_args = args
        return cls

    return deco
