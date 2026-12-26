use glib::{prelude::*, Variant};

fn main() {
    let variant = Variant::array_from_iter::<String>(
        ["synthetic-alpha", "synthetic-beta", "synthetic-gamma", "synthetic-delta"]
            .into_iter()
            .map(|s| s.to_string().to_variant()),
    );
    let mut iter = variant.array_iter_str().expect("string array");
    assert_eq!(iter.next(), Some("synthetic-alpha"));
    assert_eq!(iter.next_back(), Some("synthetic-delta"));
    assert_eq!(iter.nth(1), Some("synthetic-gamma"));
    assert_eq!(iter.next(), None);
    assert_eq!(variant.array_iter_str().unwrap().last(), Some("synthetic-delta"));
    assert_eq!(variant.array_iter_str().unwrap().nth_back(2), Some("synthetic-beta"));
    assert_eq!(
        variant.array_iter_str().unwrap().collect::<Vec<_>>(),
        vec!["synthetic-alpha", "synthetic-beta", "synthetic-gamma", "synthetic-delta"]
    );
    println!("PASS optimized glib VariantStrIter forward/backward/nth/last/collect");
}
