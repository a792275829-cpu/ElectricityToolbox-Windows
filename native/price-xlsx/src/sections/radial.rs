//! Sparse 3x3 Sobel samples. The caller keeps the same NumPy least-squares fit.
use super::Result;
use base64::{engine::general_purpose::STANDARD, Engine};
use serde::Deserialize;
use serde_json::{json, Value};

struct Gray {
    pixels: Vec<u8>,
    width: usize,
    height: usize,
}

// OpenCV BORDER_REFLECT_101, only one pixel beyond an edge is ever needed.
fn neighbors(i: usize, n: usize) -> (usize, usize) {
    if n == 1 {
        return (0, 0);
    }
    (
        if i == 0 { 1 } else { i - 1 },
        if i + 1 == n { n - 2 } else { i + 1 },
    )
}

impl Gray {
    fn sobel(&self, x: usize, y: usize) -> (f64, f64) {
        let (l, r) = neighbors(x, self.width);
        let (u, d) = neighbors(y, self.height);
        let at = |x, y| self.pixels[y * self.width + x] as i32;
        let dx = at(r, u) - at(l, u) + 2 * (at(r, y) - at(l, y)) + at(r, d) - at(l, d);
        let dy = at(l, d) - at(l, u) + 2 * (at(x, d) - at(x, u)) + at(r, d) - at(r, u);
        (dx as f64, dy as f64)
    }

    fn sample(&self, [x, y, r]: [f64; 3], angles: &[[f64; 2]]) -> [Vec<[usize; 3]>; 2] {
        let mut out = [Vec::new(), Vec::new()];
        let start = (r - 5.).max(2.);
        for (i, &[dx, dy]) in angles.iter().enumerate() {
            let mut best = [None, None];
            let mut scores = [-1., -1.];
            for step in 0..22 {
                let radius = start + step as f64 * 0.5;
                if radius >= r + 6. {
                    break;
                }
                let xx = (x + radius * dx).round_ties_even();
                let yy = (y + radius * dy).round_ties_even();
                if xx < 0. || yy < 0. || xx >= self.width as f64 || yy >= self.height as f64 {
                    continue;
                }
                let (xx, yy) = (xx as usize, yy as usize);
                let (gx, gy) = self.sobel(xx, yy);
                // The reference norm and its threshold operate on float32 arrays.
                let norm = ((gx * gx + gy * gy) as f32).sqrt();
                let radial = gx * dx + gy * dy;
                if norm <= 80. || radial.abs() <= (0.85_f32 * norm) as f64 {
                    continue;
                }
                let polarity = usize::from(radial < 0.);
                let score = radial.abs() / (1. + (radius - r).abs());
                if score > scores[polarity] {
                    best[polarity] = Some([xx, yy, i]);
                    scores[polarity] = score;
                }
            }
            for k in 0..2 {
                if let Some(point) = best[k] {
                    out[k].push(point);
                }
            }
        }
        out
    }
}

pub(super) fn radial_edges(p: &Value) -> Result<Value> {
    let [height, width] = <[usize; 2]>::deserialize(&p["shape"])?;
    let pixels = STANDARD.decode(p["gray"].as_str().ok_or("missing grayscale image")?)?;
    let angles = <Vec<[f64; 2]>>::deserialize(&p["angles"])?;
    let circles = <Vec<[f64; 3]>>::deserialize(&p["circles"])?;
    if pixels.is_empty() || height.checked_mul(width) != Some(pixels.len()) || angles.len() != 96 {
        return Err("invalid radial sampling input".into());
    }
    let gray = Gray {
        pixels,
        width,
        height,
    };
    Ok(json!(circles
        .into_iter()
        .map(|c| gray.sample(c, &angles))
        .collect::<Vec<_>>()))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn sobel_reflects_border_and_separates_polarity() {
        let gray = Gray {
            pixels: vec![0, 0, 255, 255, 0, 0],
            width: 6,
            height: 1,
        };
        assert_eq!(gray.sobel(0, 0), (0., 0.));
        assert_eq!(gray.sobel(2, 0), (1020., 0.));
        assert_eq!(gray.sobel(4, 0), (-1020., 0.));
        assert_eq!(
            gray.sample([0., 0., 2.], &[[1., 0.]]),
            [vec![[2, 0, 0]], vec![[3, 0, 0]]]
        );
        assert!(radial_edges(&json!({"shape":[1,1],"gray":"","angles":[],"circles":[]})).is_err());
    }
}
