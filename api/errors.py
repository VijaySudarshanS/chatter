from flask import jsonify


def unavailable_response(message, log_message, *log_args):
    from app import app

    app.logger.exception(log_message, *log_args)
    return jsonify(error=message), 503
