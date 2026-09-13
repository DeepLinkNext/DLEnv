//! Transient deployment helper. No persistent deployment service.
fn main() {
    #[cfg(target_os = "linux")]
    {
        use std::io::Read;
        use std::io::Write;
        let args = std::env::args().collect::<Vec<_>>();
        let result = if args.len() == 2 && args[1] == "--request" {
            let mut bytes = Vec::new();
            std::io::stdin()
                .take(4 * 1024 * 1024)
                .read_to_end(&mut bytes)
                .unwrap();
            uenv_server::infrastructure::deployment::systemd_host::request(&bytes).and_then(|v| {
                std::io::stdout()
                    .write_all(serde_json::to_string(&v).unwrap().as_bytes())
                    .map_err(|_| uenv_contracts::ControlError::new("RESPONSE_WRITE_FAILED"))
            })
        } else if args.len() == 3 && args[1] == "--run-worker" {
            uenv_server::infrastructure::deployment::systemd_host::run_worker(std::path::Path::new(
                &args[2],
            ))
        } else {
            Err(uenv_contracts::ControlError::new(
                "INVALID_DEPLOYMENT_COMMAND",
            ))
        };
        if let Err(error) = result {
            eprintln!("{}", error.code);
            std::process::exit(1);
        }
    }
    #[cfg(not(target_os = "linux"))]
    {
        eprintln!("Managed Worker deployment requires Linux/systemd");
        std::process::exit(1);
    }
}
