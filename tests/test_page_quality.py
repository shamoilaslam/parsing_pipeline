"""Page quality flags measured from the page image: blurred, dark_band, photo_of_page."""

import cv2
import numpy as np

from docintel.page_quality import page_flags


def paper(color=(225, 225, 225), width=900, height=1270):
    return np.full((height, width, 3), color, np.uint8)


def with_text(image):
    out = image.copy()
    for row in range(12):
        cv2.putText(out, "The vendor agrees to sell the plot described in the schedule.", (60, 90 + row * 90),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.8, (40, 40, 40), 2, cv2.LINE_AA)
    return out


def test_a_sharp_clean_scan_has_no_flags():
    assert page_flags(with_text(paper())) == []


def test_a_blurred_page_is_flagged_blurred():
    assert "blurred" in page_flags(cv2.GaussianBlur(with_text(paper()), (0, 0), 4))


def test_a_dark_band_down_either_edge_is_flagged_and_text_alone_is_not():
    right, left = with_text(paper()), with_text(paper())
    right[:, -30:] = 55
    left[:, :30] = 55
    assert "dark_band" in page_flags(right) and "dark_band" in page_flags(left)


def test_a_coloured_uneven_capture_is_flagged_as_a_photo_of_a_page():
    image = with_text(paper((205, 225, 235)))  # warm paper, as a phone camera sees it
    yy, xx = np.mgrid[0:image.shape[0], 0:image.shape[1]]
    shade = (1.0 - 0.35 * ((xx / image.shape[1]) ** 2 + (yy / image.shape[0]) ** 2) / 2)[..., None]
    assert "photo_of_page" in page_flags((image * shade).astype(np.uint8))


def test_a_photo_with_dark_corners_does_not_also_get_a_dark_band():
    image = with_text(paper((205, 225, 235)))
    yy, xx = np.mgrid[0:image.shape[0], 0:image.shape[1]]
    shade = (1.0 - 0.4 * ((xx / image.shape[1] - 0.5) ** 2 * 4))[..., None]  # darker towards both side edges
    flags = page_flags((image * shade).astype(np.uint8))
    assert "photo_of_page" in flags and "dark_band" not in flags


def test_the_size_of_the_image_does_not_change_the_answer():
    page = with_text(paper())
    assert page_flags(cv2.resize(page, None, fx=2, fy=2)) == page_flags(page) == []
    blurred = cv2.GaussianBlur(page, (0, 0), 4)
    assert "blurred" in page_flags(cv2.resize(blurred, None, fx=2, fy=2))


def test_a_blank_or_tiny_image_is_not_flagged_for_anything():
    assert page_flags(paper()) == [] and page_flags(np.zeros((0, 0, 3), np.uint8)) == []
