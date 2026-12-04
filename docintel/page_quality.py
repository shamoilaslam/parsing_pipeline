"""What is wrong with a page as an image: blurred, dark_band, photo_of_page.

Measured on the page image resized to a fixed width, so a render at any zoom gives the same answer.  The
thresholds were fitted on the synthetic casefile that came first (rekodiq) and checked on the second
(landsale) without refitting.  Shipped, on the scanned and photographed pages of both:
``dark_band`` 26 of 26 found, no false alarm; ``blurred`` 23 of 26 low-resolution pages found, with 9 more
pages flagged that the key does not call low-resolution (every scan there carries some blur, so these are
mostly true blur the key does not list); ``photo_of_page`` 22 of 23 real photos found, with 5 false alarms
on 130 scans.  The two that can be wrong are advisory.

Not detected: a page cut off at the right edge.  Its sign (text running into the border) did not separate
from clean pages, and a flag that cannot be trusted is worse than none.

A flag is a reason to look at the page, never a reason to change its text.
"""

from __future__ import annotations

import cv2
import numpy as np

WIDTH = 900  # pixels: every image is measured at this width
MIN_INK = 0.002  # of the page must be ink before sharpness means anything
BLUR_BELOW = 150.0  # variance of the Laplacian
DARK_BAND_BELOW = 0.935  # darkest edge column, as a share of the paper
EDGE = 0.04  # of the width, at each side, searched for a band
COLOUR_ABOVE = 3.4  # mean saturation (0-255) of a page photographed in colour


def page_flags(image: np.ndarray) -> list[str]:
    """Flags for one page image (BGR or grey), in a fixed order."""
    if image is None or image.ndim < 2 or min(image.shape[:2]) < 50:
        return []
    height, width = image.shape[:2]
    scale = WIDTH / width
    small = cv2.resize(image, (WIDTH, max(1, round(height * scale))), interpolation=cv2.INTER_AREA)
    grey = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small
    paper = float(np.percentile(grey, 90))
    if paper < 1:
        return []
    flags = []
    inked = float((grey < paper * 0.6).mean()) >= MIN_INK
    if inked and cv2.Laplacian(grey, cv2.CV_64F).var() < BLUR_BELOW:
        flags.append("blurred")
    photo = small.ndim == 3 and float(cv2.cvtColor(small, cv2.COLOR_BGR2HSV)[:, :, 1].mean()) > COLOUR_ABOVE
    edge = max(4, int(WIDTH * EDGE))
    columns = grey.mean(axis=0)
    if not photo and min(columns[:edge].min(), columns[-edge:].min()) / paper < DARK_BAND_BELOW:
        flags.append("dark_band")  # a photo's shading darkens its edges without being a scanner's band
    if photo:
        flags.append("photo_of_page")
    return flags
