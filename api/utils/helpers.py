from flask import request


def check_low_prio():

    return request.args.get("low_priority", "false").lower() == "true"
