"""/w: exact vertical reference, received XP values and level boundaries."""
import logging,time
from PIL import Image,ImageDraw
from .common import LOCK,clean
from .layers import base,label,photo,encode,GOLD,SILVER,BRONZE

SIZE=(1229,1536)
CENTERS=(430,529,627,725,823,921,1018,1117,1215,1313)
LOG=logging.getLogger('media_guard.rank44.w')

def render(rows, avatars, *, output='JPEG', return_layout=False):
    # BEHANC_W_PHOTO_GLASS_62846: delegation only. XP/controller/integration unchanged.
    from .w_photo_v62846 import render as _render_photo
    return _render_photo(rows, avatars, output=output, return_layout=return_layout)
