"""Pixel transforms for newly uploaded or captured Vision images."""

from PIL import ExifTags, Image, ImageOps


def orient_image(image: Image.Image) -> Image.Image:
    if image.getexif().get(ExifTags.Base.Orientation) not in range(2, 9):
        return image
    return ImageOps.exif_transpose(image)


def resize_to_max_dimension(image: Image.Image, maximum: int) -> Image.Image:
    width, height = image.size
    longest = max(width, height)
    if maximum <= 0 or longest <= maximum:
        return image
    size = (max(1, width * maximum // longest), max(1, height * maximum // longest))
    return image.resize(size, Image.Resampling.LANCZOS)


def flatten_transparency(image: Image.Image) -> Image.Image:
    if image.mode not in ("RGBA", "P", "PA", "LA") and "transparency" not in image.info:
        return image
    rgba = image.convert("RGBA")
    background = Image.new("RGB", image.size, "white")
    background.paste(rgba, mask=rgba.getchannel("A"))
    return background
