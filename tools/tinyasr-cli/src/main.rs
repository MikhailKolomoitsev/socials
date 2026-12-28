//! tinyasr-cli <тека з моделями> <потоки> < audio.f32le (моно, 16 кГц)
//! → {"lang":"uk","other":"pl","other_p":0.9,"words":[{"text":..,"start":..,"end":..}]}
//! lang — найімовірніша мова з тих, що знає модель; other — найімовірніша з усіх. Без мовлення lang = "".
use std::io::Read;

fn quote(s: &str) -> String {
    let mut o = String::from("\"");
    for c in s.chars() {
        match c {
            '"' | '\\' => { o.push('\\'); o.push(c) }
            c if (c as u32) < 32 => o.push_str(&format!("\\u{:04x}", c as u32)),
            c => o.push(c),
        }
    }
    o.push('"');
    o
}

fn run() -> Result<(), String> {
    let args: Vec<String> = std::env::args().collect();
    let dir = args.get(1).ok_or("usage: tinyasr-cli DIR THREADS < pcm")?;
    let threads: usize = args.get(2).and_then(|t| t.parse().ok()).unwrap_or(1);
    let mut raw = Vec::new();
    std::io::stdin().lock().read_to_end(&mut raw).map_err(|e| e.to_string())?;
    let pcm: Vec<f32> = raw.chunks_exact(4).map(|b| f32::from_le_bytes([b[0], b[1], b[2], b[3]])).collect();
    drop(raw);
    let read = |n: &str| std::fs::read(format!("{dir}/{n}")).map_err(|e| format!("{n}: {e}"));

    let vad = read("silero_vad.onnx")?;
    let mut models = tinyasr::Models::load_file(format!("{dir}/en-ru-uk.tzf"), format!("{dir}/silero_vad.onnx"))?;
    models.set_threads(threads);
    let mut lid = tinyasr::lid::Model::from_bytes(&read("tinylid.bin")?).ok_or_else_msg("tinylid.bin")?;
    lid.set_vad(&vad).ok_or_else_msg("tinylid vad")?;
    lid.set_threads(threads);

    let head = &pcm[..pcm.len().min(60 * 16000)];
    let Some((lang, _)) = lid.detect(head, &models.langs()) else {
        println!("{{\"lang\":\"\",\"other\":\"\",\"other_p\":0,\"words\":[]}}");
        return Ok(());
    };
    let (other, p) = lid.detect(head, &[]).unwrap_or((lang.clone(), 0.0));

    let mut t = tinyasr::Transcription::new(&models, &lang, tinyasr::DEFAULT_BEAM)?;
    let mut out: Vec<tinyasr::Word> = Vec::new();
    for c in pcm.chunks(16000) {
        t.push(c);
        while let Some(w) = t.next() { out.extend(w) }
    }
    t.finish();
    while let Some(w) = t.next() { out.extend(w) }
    let words: Vec<String> = out.iter()
        .map(|w| format!("{{\"text\":{},\"start\":{:.3},\"end\":{:.3}}}", quote(&w.text), w.start, w.end)).collect();
    println!("{{\"lang\":{},\"other\":{},\"other_p\":{:.3},\"words\":[{}]}}", quote(&lang), quote(&other), p, words.join(","));
    Ok(())
}

trait OrMsg<T> { fn ok_or_else_msg(self, what: &str) -> Result<T, String>; }
impl<T> OrMsg<T> for Option<T> { fn ok_or_else_msg(self, w: &str) -> Result<T, String> { self.ok_or(format!("{w}: bad file")) } }
impl<T, E: std::fmt::Debug> OrMsg<T> for Result<T, E> { fn ok_or_else_msg(self, w: &str) -> Result<T, String> { self.map_err(|e| format!("{w}: {e:?}")) } }

fn main() {
    if let Err(e) = run() { eprintln!("{e}"); std::process::exit(1) }
}
