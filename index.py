import os
from app.main import app

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    # Enable debug mode for hot reloading during redesign
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.jinja_env.auto_reload = True
    app.run(host="0.0.0.0", port=port, debug=True)
