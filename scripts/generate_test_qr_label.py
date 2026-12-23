import qrcode
from PIL import Image, ImageDraw, ImageFont


def load_font(size: int):
    candidates = [
        "arial.ttf",
        "DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def draw_centered_text(draw, text, y, font, fill="black", width=800):
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    x = (width - tw) // 2
    draw.text((x, y), text, font=font, fill=fill)
    return th


STEP = 1 << 29  # 536870912
OFFSET = 65621  # 0x10055


def generate_main_code(sub_code: int) -> str:
    """由 5 位副编号推导 18 位主编号"""
    main_int = (sub_code - 1) * STEP + OFFSET
    return f"{main_int:018d}"


def generate_test_label(
        sub_code="28034",
        end_validity="17-08-2027",
        output="output/test_label_sample.png",
):
    # 核心逻辑：由 sub_code 自动生成主编号
    qr_data = generate_main_code(int(sub_code))

    W, H = 800, 950
    top_h, bottom_h = 350, 70

    img = Image.new("RGB", (W, H), "white")
    draw = ImageDraw.Draw(img)

    # 通用色带（仅模拟版式，不代表任何真实品牌）
    band_color = (198, 202, 224)
    draw.rectangle([0, 0, W, top_h], fill=band_color)
    draw.rectangle([0, H - bottom_h, W, H], fill=band_color)

    font_brand = load_font(54)
    font_num = load_font(36)
    font_sub = load_font(38)
    font_valid = load_font(40)

    # 通用占位标题
    # draw_centered_text(draw, "IMPARK", 70, font_brand, fill=(30, 30, 30), width=W)
    # draw_centered_text(draw, "ATRIA", 140, load_font(28), fill=(30, 30, 30), width=W)
    # draw_centered_text(draw, "Goodlife", 190, load_font(28), fill=(30, 30, 30), width=W)

    draw_centered_text(draw, "SAMPLE", 70, font_brand, fill=(30, 30, 30), width=W)

    # 二维码
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=0,
    )
    qr.add_data(qr_data)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="black", back_color="transparent").convert("RGBA")

    qr_size = 400
    qr_img = qr_img.resize((qr_size, qr_size), Image.Resampling.NEAREST)
    qr_x = (W - qr_size) // 2
    qr_y = 280
    img.paste(qr_img, (qr_x, qr_y), qr_img)

    # 编号与附属码
    draw_centered_text(draw, qr_data, 715, font_num, fill="black", width=W)
    draw_centered_text(draw, sub_code, 765, font_sub, fill="black", width=W)

    # 有效期
    draw_centered_text(
        draw,
        f"End validity: {end_validity}",
        H - bottom_h + 10,
        font_valid,
        fill=(20, 20, 20),
        width=W,
    )

    # 添加明显水印
    img.save(output, quality=95)
    print(f"Saved: {output}")


if __name__ == "__main__":
    generate_test_label(
        sub_code="28024",
        end_validity="17-08-2027")
