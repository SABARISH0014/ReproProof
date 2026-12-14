fn main() {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .build()
        .expect("build current-thread runtime");
    runtime.block_on(async {
        println!("tokio runtime ready");
    });
}
