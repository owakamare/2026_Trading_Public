fn main() -> Result<(), Box<dyn std::error::Error>> {
    println!("cargo:rerun-if-changed=proto/service.proto");
    let protoc = protoc_bin_vendored::protoc_bin_path()?;
    let include = protoc_bin_vendored::include_path()?;
    std::env::set_var("PROTOC", protoc);
    tonic_build::configure().build_server(true).compile_protos(
        &["proto/service.proto"],
        &[
            "proto",
            include.to_str().ok_or("invalid protoc include path")?,
        ],
    )?;
    Ok(())
}
