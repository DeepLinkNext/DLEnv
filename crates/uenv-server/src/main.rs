//! Default executable: only unified uenv.v1 services.
#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    uenv_server::bootstrap::run().await
}
