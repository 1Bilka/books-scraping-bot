FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    BOOKBOT_DATA_DIR=/data \
    BOOKBOT_IN_CONTAINER=1 \
    CHROME_BIN=/usr/bin/chromium \
    CHROMEDRIVER_BIN=/usr/bin/chromedriver

# Debian ships chromium and a *version-matched* chromedriver in main for arm64.
# That matters twice over: Google publishes no official Chrome build for
# linux/arm64 at all and pairing the two from the same package set removes the
# usual browser/driver version-drift breakage.
#
# xvfb is not optional: UC Mode runs a genuinely headed browser against a
# virtual display, because headless is a detection signal in its own right.
#
# python3-tk is not optional either: UC Mode imports pyautogui, which calls
# sys.exit() at import when tkinter is missing, killing the browser tier before it
# opens a page.
RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium \
        chromium-driver \
        xvfb \
        xauth \
        python3-tk \
        ca-certificates \
        fonts-liberation \
        fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# SeleniumBase would normally download its own chromedriver, but Chrome for
# Testing publishes no linux-arm64 driver, so that download fails on Apple
# Silicon. Seed its driver directory from the Debian package instead. `uc_driver`
# is the copy UC Mode patches at runtime, so it must be writable by the app user.
RUN SB_DIR="$(python -c 'import os,seleniumbase; print(os.path.dirname(seleniumbase.__file__))')" \
    && mkdir -p "$SB_DIR/drivers" \
    && cp /usr/bin/chromedriver "$SB_DIR/drivers/chromedriver" \
    && cp /usr/bin/chromedriver "$SB_DIR/drivers/uc_driver" \
    && chmod 0777 "$SB_DIR/drivers" \
    && chmod 0755 "$SB_DIR/drivers/chromedriver" \
    && chmod 0777 "$SB_DIR/drivers/uc_driver"

COPY bot/ ./bot/
COPY config/ ./config/

RUN useradd --create-home --uid 1000 bot \
    && mkdir -p /data \
    && chown -R bot:bot /app /data

USER bot

ENTRYPOINT ["python", "-m", "bot"]
CMD ["--help"]
