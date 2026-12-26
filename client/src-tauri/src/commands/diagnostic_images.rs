//! Apply the shared small UID mask to native MaaFramework error screenshots (PNG & JPEG).
use std::io::Cursor;

use image::{DynamicImage, ImageFormat, Rgba};
use serde::Deserialize;

#[derive(Deserialize)]
struct Policy {
    reference_size: [u32; 2],
    uid_roi: [u32; 4],
}

/// Fail-closed UID sanitizer for diagnostic screenshots.
///
/// Format is detected from magic bytes (`image::guess_format`), never by file extension.
/// Unsupported or malformed images return `Err(...)` so callers never bundle unmasked data.
pub(crate) fn sanitize_image(bytes: &[u8]) -> Result<Vec<u8>, String> {
    let format = image::guess_format(bytes).map_err(|error| error.to_string())?;
    if !matches!(format, ImageFormat::Png | ImageFormat::Jpeg) {
        return Err(format!("unsupported diagnostic image format: {format:?}"));
    }

    let mut image = image::load_from_memory_with_format(bytes, format)
        .map_err(|error| error.to_string())?
        .to_rgba8();
    let (width, height) = image.dimensions();

    // Skip only tiny cropped icons/templates; mask the UID corner proportionally
    // for every full-frame screenshot regardless of resolution (including 1366x768, 1600x900, etc.).
    if width < 640 || height < 360 {
        return Ok(bytes.to_vec());
    }

    let policy: Policy = serde_json::from_str(include_str!(
        "../../../../resource/data/diagnostic_images.json"
    ))
    .map_err(|error| error.to_string())?;
    let [x, y, w, h] = policy.uid_roi;
    let ref_w = u64::from(policy.reference_size[0]);
    let ref_h = u64::from(policy.reference_size[1]);
    let scale_x =
        |value: u32| ((u64::from(value) * u64::from(width) + ref_w / 2) / ref_w) as u32;
    let scale_y =
        |value: u32| ((u64::from(value) * u64::from(height) + ref_h / 2) / ref_h) as u32;

    let x_start = scale_x(x).min(scale_y(x)).min(width);
    let x_end = scale_x(x + w).max(scale_y(x + w)).min(width);
    let y_start = scale_y(y).min(height);
    let y_end = scale_y(y + h).min(height);

    for py in y_start..y_end {
        for px in x_start..x_end {
            image.put_pixel(px, py, Rgba([0, 0, 0, 255]));
        }
    }

    let mut encoded = Cursor::new(Vec::new());
    match format {
        ImageFormat::Png => {
            DynamicImage::ImageRgba8(image)
                .write_to(&mut encoded, ImageFormat::Png)
                .map_err(|error| error.to_string())?;
        }
        ImageFormat::Jpeg => {
            let rgb = DynamicImage::ImageRgba8(image).to_rgb8();
            DynamicImage::ImageRgb8(rgb)
                .write_to(&mut encoded, ImageFormat::Jpeg)
                .map_err(|error| error.to_string())?;
        }
        _ => unreachable!(),
    }
    Ok(encoded.into_inner())
}

#[allow(dead_code)]
pub(crate) fn sanitize_png(bytes: &[u8]) -> Result<Vec<u8>, String> {
    sanitize_image(bytes)
}

#[cfg(test)]
mod tests {
    use super::*;
    use image::{Rgb, RgbImage, RgbaImage};

    fn make_white_png(width: u32, height: u32) -> Vec<u8> {
        let img = RgbaImage::from_pixel(width, height, Rgba([255, 255, 255, 255]));
        let mut buf = Cursor::new(Vec::new());
        DynamicImage::ImageRgba8(img)
            .write_to(&mut buf, ImageFormat::Png)
            .expect("encode png");
        buf.into_inner()
    }

    fn make_white_jpeg(width: u32, height: u32) -> Vec<u8> {
        let img = RgbImage::from_pixel(width, height, Rgb([255, 255, 255]));
        let mut buf = Cursor::new(Vec::new());
        DynamicImage::ImageRgb8(img)
            .write_to(&mut buf, ImageFormat::Jpeg)
            .expect("encode jpeg");
        buf.into_inner()
    }

    #[test]
    fn masks_uid_roi_on_standard_720p_png() {
        let input = make_white_png(1280, 720);
        let output = sanitize_image(&input).expect("sanitize 720p png");
        let decoded = image::load_from_memory(&output).expect("decode").to_rgba8();
        assert_eq!(decoded.get_pixel(10, 710).0, [0, 0, 0, 255]);
        assert_eq!(decoded.get_pixel(1200, 10).0, [255, 255, 255, 255]);
    }

    #[test]
    fn masks_uid_roi_on_non_standard_resolutions_png() {
        for (w, h) in [(1600, 900), (1366, 768)] {
            let input = make_white_png(w, h);
            let output = sanitize_image(&input).expect("sanitize non-standard png");
            let decoded = image::load_from_memory(&output).expect("decode").to_rgba8();
            assert_eq!(
                decoded.get_pixel(10, h - 10).0,
                [0, 0, 0, 255],
                "bottom-left UID corner must be masked for {w}x{h}"
            );
            assert_eq!(
                decoded.get_pixel(w - 10, 10).0,
                [255, 255, 255, 255],
                "top-right pixel must stay untouched for {w}x{h}"
            );
        }
    }

    #[test]
    fn masks_uid_roi_on_jpeg() {
        let input = make_white_jpeg(1280, 720);
        let output = sanitize_image(&input).expect("sanitize jpeg");
        assert_eq!(
            image::guess_format(&output).expect("guess output format"),
            ImageFormat::Jpeg
        );
        let decoded = image::load_from_memory(&output).expect("decode jpeg").to_rgb8();
        let bottom_left = decoded.get_pixel(16, 704).0;
        assert!(
            bottom_left[0] < 16 && bottom_left[1] < 16 && bottom_left[2] < 16,
            "expected masked bottom-left pixel near black, got {bottom_left:?}"
        );
        let top_right = decoded.get_pixel(1200, 16).0;
        assert!(
            top_right[0] > 240 && top_right[1] > 240 && top_right[2] > 240,
            "expected unmasked top-right pixel near white, got {top_right:?}"
        );
    }

    #[test]
    fn skips_tiny_crop_and_rejects_invalid_bytes() {
        let tiny = make_white_png(320, 240);
        let out = sanitize_image(&tiny).expect("tiny crop allowed");
        assert_eq!(out, tiny);

        assert!(sanitize_image(b"not-an-image").is_err());
    }
}
