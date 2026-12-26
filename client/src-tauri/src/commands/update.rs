//! 更新安装相关命令
//!
//! 提供解压、增量/全量更新、文件移动等功能

use log::{info, warn};
use std::io::{Read, Write};
use std::path::{Component, Path, PathBuf};

use super::project_patch::checked_join;
use super::types::ChangesJson;
use super::utils::{get_app_data_dir, get_exe_directory};

/// 解压包安全上限：最大文件/目录条目数与最大总解压字节数（2 GiB），防止 ZIP/TAR 炸弹。
const MAX_ARCHIVE_ENTRIES: usize = 20_000;
const MAX_ARCHIVE_UNCOMPRESSED_BYTES: u64 = 2 * 1024 * 1024 * 1024;

/// 将可能尚未创建的路径解析为规范绝对路径：
/// - 已有前缀使用 `std::fs::canonicalize` 解析（可识别指向外部的符号链接）；
/// - 尚未创建的尾段禁止包含 `..`（`Component::ParentDir`）。
fn canonicalize_with_nonexistent_tail(path: &Path) -> Result<PathBuf, String> {
    if path.as_os_str().is_empty() || path.to_string_lossy().contains('\0') {
        return Err("路径无效或为空".into());
    }
    if !path.is_absolute() {
        return Err(format!("仅允许绝对路径: {}", path.display()));
    }

    if std::fs::symlink_metadata(path).is_ok() {
        return std::fs::canonicalize(path)
            .map_err(|e| format!("无法规范化路径 [{}]: {}", path.display(), e));
    }

    let mut cur = path.to_path_buf();
    let mut tail: Vec<std::ffi::OsString> = Vec::new();
    while std::fs::symlink_metadata(&cur).is_err() {
        match cur.components().next_back() {
            Some(Component::Normal(name)) => {
                tail.push(name.to_os_string());
                if !cur.pop() {
                    return Err(format!("无法解析父目录: {}", path.display()));
                }
            }
            Some(Component::CurDir) => {
                if !cur.pop() {
                    return Err(format!("无法解析父目录: {}", path.display()));
                }
            }
            Some(Component::ParentDir) => {
                return Err(format!("路径不允许包含 '..': {}", path.display()));
            }
            _ => {
                return Err(format!("路径缺少有效的现有父目录: {}", path.display()));
            }
        }
    }

    let mut base = std::fs::canonicalize(&cur)
        .map_err(|e| format!("无法规范化父目录 [{}]: {}", cur.display(), e))?;
    for part in tail.into_iter().rev() {
        base.push(part);
    }
    Ok(base)
}

fn allowed_app_roots() -> Result<Vec<PathBuf>, String> {
    let mut roots = Vec::with_capacity(2);
    if let Ok(app_data) = get_app_data_dir() {
        if let Ok(canon) = canonicalize_with_nonexistent_tail(&app_data) {
            roots.push(canon);
        }
    }
    if let Ok(exe_dir) = get_exe_directory() {
        if let Ok(canon) = canonicalize_with_nonexistent_tail(&exe_dir) {
            if !roots.iter().any(|r| r == &canon) {
                roots.push(canon);
            }
        }
    }
    if roots.is_empty() {
        return Err("无法解析应用允许的根目录".into());
    }
    Ok(roots)
}

/// 校验路径是否位于应用数据目录（`get_app_data_dir()`）或程序目录（`get_exe_directory()`）范围内。
pub(super) fn validate_app_scoped_path(path: &Path) -> Result<PathBuf, String> {
    let resolved = canonicalize_with_nonexistent_tail(path)?;
    let roots = allowed_app_roots()?;
    if roots.iter().any(|root| resolved.starts_with(root)) {
        Ok(resolved)
    } else {
        Err(format!("路径超出应用允许范围: {}", path.display()))
    }
}

/// 校验路径必须严格位于应用允许根目录之下（不能等于根目录本身，用于删除/移动/解压目标）。
fn validate_strict_child_of_app_roots(path: &Path) -> Result<PathBuf, String> {
    let resolved = canonicalize_with_nonexistent_tail(path)?;
    let roots = allowed_app_roots()?;
    if roots
        .iter()
        .any(|root| resolved.starts_with(root) && resolved != *root)
    {
        Ok(resolved)
    } else {
        Err(format!("路径必须位于应用目录内部: {}", path.display()))
    }
}

fn check_no_symlink_components(root: &Path, rel: &Path) -> Result<(), String> {
    let mut cur = root.to_path_buf();
    for comp in rel.components() {
        let Component::Normal(part) = comp else {
            return Err(format!("压缩包路径包含非法组件: {}", rel.display()));
        };
        cur.push(part);
        if let Ok(meta) = std::fs::symlink_metadata(&cur) {
            if meta.file_type().is_symlink() {
                return Err(format!("目标路径包含符号链接: {}", cur.display()));
            }
        }
    }
    Ok(())
}

fn copy_bounded<R: Read, W: Write>(
    reader: &mut R,
    writer: &mut W,
    max_bytes: u64,
) -> Result<u64, String> {
    let mut buf = [0u8; 64 * 1024];
    let mut written: u64 = 0;
    loop {
        let n = reader
            .read(&mut buf)
            .map_err(|e| format!("读取压缩包数据失败: {}", e))?;
        if n == 0 {
            break;
        }
        let next = written
            .checked_add(n as u64)
            .ok_or_else(|| "更新包解压总大小溢出".to_string())?;
        if next > max_bytes {
            return Err("更新包解压总大小超过安全上限".into());
        }
        writer
            .write_all(&buf[..n])
            .map_err(|e| format!("写入解压文件失败: {}", e))?;
        written = next;
    }
    Ok(written)
}

/// 解压压缩文件到指定目录，支持 zip 和 tar.gz/tgz 格式
#[tauri::command]
pub fn extract_zip(zip_path: String, dest_dir: String) -> Result<(), String> {
    info!("extract_zip called: {} -> {}", zip_path, dest_dir);

    let scoped_zip = validate_app_scoped_path(Path::new(&zip_path))?;
    let scoped_dest = validate_strict_child_of_app_roots(Path::new(&dest_dir))?;

    let path_lower = zip_path.to_lowercase();

    // 根据文件扩展名判断格式
    if path_lower.ends_with(".tar.gz") || path_lower.ends_with(".tgz") {
        extract_tar_gz(&scoped_zip, &scoped_dest)
    } else {
        extract_zip_file(&scoped_zip, &scoped_dest)
    }
}

/// 解压 ZIP 文件
fn extract_zip_file(zip_path: &Path, dest_dir: &Path) -> Result<(), String> {
    extract_zip_file_with_limits(
        zip_path,
        dest_dir,
        MAX_ARCHIVE_ENTRIES,
        MAX_ARCHIVE_UNCOMPRESSED_BYTES,
    )
}

fn extract_zip_file_with_limits(
    zip_path: &Path,
    dest_dir: &Path,
    max_entries: usize,
    max_total_bytes: u64,
) -> Result<(), String> {
    let file = std::fs::File::open(zip_path)
        .map_err(|e| format!("无法打开 ZIP 文件 [{}]: {}", zip_path.display(), e))?;

    let mut archive =
        zip::ZipArchive::new(file).map_err(|e| format!("无法解析 ZIP 文件: {}", e))?;

    if archive.len() > max_entries {
        return Err(format!(
            "更新包条目数过多（{} > {}），已拒绝解压",
            archive.len(),
            max_entries
        ));
    }

    // 确保目标目录存在
    std::fs::create_dir_all(dest_dir)
        .map_err(|e| format!("无法创建目录 [{}]: {}", dest_dir.display(), e))?;

    let mut total_written: u64 = 0;

    for i in 0..archive.len() {
        let mut entry = archive
            .by_index(i)
            .map_err(|e| format!("无法读取 ZIP 条目 {}: {}", i, e))?;

        let is_unix_symlink = entry
            .unix_mode()
            .is_some_and(|mode| (mode & 0o170000) == 0o120000);
        if entry.is_symlink() || is_unix_symlink {
            return Err(format!("更新包包含不允许的符号链接：{}", entry.name()));
        }

        let rel_path = match entry.enclosed_name() {
            Some(path)
                if !path.as_os_str().is_empty()
                    && path.components().all(|c| matches!(c, Component::Normal(_))) =>
            {
                path.to_path_buf()
            }
            _ => return Err(format!("更新包文件路径无效：{}", entry.name())),
        };

        check_no_symlink_components(dest_dir, &rel_path)?;
        let outpath = dest_dir.join(&rel_path);

        if entry.is_dir() || entry.name().ends_with('/') {
            // 目录
            std::fs::create_dir_all(&outpath)
                .map_err(|e| format!("无法创建目录 [{}]: {}", outpath.display(), e))?;
        } else {
            // 文件
            let remaining = max_total_bytes.saturating_sub(total_written);
            if entry.size() > remaining {
                return Err("更新包解压总大小超过安全上限".into());
            }
            if let Some(p) = outpath.parent() {
                if !p.exists() {
                    std::fs::create_dir_all(p)
                        .map_err(|e| format!("无法创建父目录 [{}]: {}", p.display(), e))?;
                }
            }
            let mut outfile = std::fs::File::create(&outpath)
                .map_err(|e| format!("无法创建文件 [{}]: {}", outpath.display(), e))?;
            let written = copy_bounded(&mut entry, &mut outfile, remaining)?;
            total_written = total_written
                .checked_add(written)
                .ok_or_else(|| "更新包解压总大小溢出".to_string())?;
            // The macOS package carries executables (app binary, python, maafw); keep only rwx bits (strip setuid/setgid/sticky).
            #[cfg(unix)]
            if let Some(mode) = entry.unix_mode() {
                use std::os::unix::fs::PermissionsExt;
                std::fs::set_permissions(&outpath, std::fs::Permissions::from_mode(mode & 0o0777))
                    .map_err(|e| format!("无法设置权限 [{}]: {}", outpath.display(), e))?;
            }
        }
    }

    info!("extract_zip success");
    Ok(())
}

/// 解压 tar.gz/tgz 文件
fn extract_tar_gz(tar_path: &Path, dest_dir: &Path) -> Result<(), String> {
    extract_tar_gz_with_limits(
        tar_path,
        dest_dir,
        MAX_ARCHIVE_ENTRIES,
        MAX_ARCHIVE_UNCOMPRESSED_BYTES,
    )
}

fn extract_tar_gz_with_limits(
    tar_path: &Path,
    dest_dir: &Path,
    max_entries: usize,
    max_total_bytes: u64,
) -> Result<(), String> {
    use flate2::read::GzDecoder;
    use tar::Archive;

    let file = std::fs::File::open(tar_path)
        .map_err(|e| format!("无法打开 tar.gz 文件 [{}]: {}", tar_path.display(), e))?;

    let gz = GzDecoder::new(file);
    let mut archive = Archive::new(gz);

    // 确保目标目录存在
    std::fs::create_dir_all(dest_dir)
        .map_err(|e| format!("无法创建目录 [{}]: {}", dest_dir.display(), e))?;

    let entries = archive
        .entries()
        .map_err(|e| format!("无法读取 tar.gz 条目列表: {}", e))?;

    let mut entry_count: usize = 0;
    let mut total_written: u64 = 0;

    for item in entries {
        let mut entry = item.map_err(|e| format!("无法解析 tar.gz 条目: {}", e))?;
        entry_count += 1;
        if entry_count > max_entries {
            return Err(format!(
                "更新包条目数过多（超过 {}），已拒绝解压",
                max_entries
            ));
        }

        let entry_type = entry.header().entry_type();
        if entry_type.is_symlink()
            || entry_type.is_hard_link()
            || entry_type.is_character_special()
            || entry_type.is_block_special()
            || entry_type.is_fifo()
            || (!entry_type.is_file() && !entry_type.is_dir())
        {
            return Err(format!("更新包包含不允许的条目类型: {:?}", entry_type));
        }

        let raw_path = entry
            .path()
            .map_err(|e| format!("无法读取 tar.gz 条目路径: {}", e))?;
        let mut clean_rel = PathBuf::new();
        for comp in raw_path.components() {
            match comp {
                Component::Normal(part) => clean_rel.push(part),
                Component::CurDir => {}
                Component::ParentDir | Component::RootDir | Component::Prefix(_) => {
                    return Err(format!("更新包路径包含非法遍历组件: {}", raw_path.display()));
                }
            }
        }
        if clean_rel.as_os_str().is_empty() {
            if entry_type.is_dir() {
                continue;
            }
            return Err(format!("更新包文件路径无效: {}", raw_path.display()));
        }

        check_no_symlink_components(dest_dir, &clean_rel)?;
        let outpath = dest_dir.join(&clean_rel);

        if entry_type.is_dir() {
            std::fs::create_dir_all(&outpath)
                .map_err(|e| format!("无法创建目录 [{}]: {}", outpath.display(), e))?;
        } else {
            let remaining = max_total_bytes.saturating_sub(total_written);
            let declared_size = entry
                .header()
                .size()
                .map_err(|e| format!("无法读取 tar.gz 条目大小: {}", e))?;
            if declared_size > remaining {
                return Err("更新包解压总大小超过安全上限".into());
            }
            if let Some(p) = outpath.parent() {
                if !p.exists() {
                    std::fs::create_dir_all(p)
                        .map_err(|e| format!("无法创建父目录 [{}]: {}", p.display(), e))?;
                }
            }
            let mut outfile = std::fs::File::create(&outpath)
                .map_err(|e| format!("无法创建文件 [{}]: {}", outpath.display(), e))?;
            let written = copy_bounded(&mut entry, &mut outfile, remaining)?;
            total_written = total_written
                .checked_add(written)
                .ok_or_else(|| "更新包解压总大小溢出".to_string())?;
            #[cfg(unix)]
            if let Ok(mode) = entry.header().mode() {
                use std::os::unix::fs::PermissionsExt;
                std::fs::set_permissions(&outpath, std::fs::Permissions::from_mode(mode & 0o0777))
                    .map_err(|e| format!("无法设置权限 [{}]: {}", outpath.display(), e))?;
            }
        }
    }

    info!("extract_tar_gz success");
    Ok(())
}

/// 检查解压目录中是否存在 changes.json（增量包标识）
#[tauri::command]
pub fn check_changes_json(extract_dir: String) -> Result<Option<ChangesJson>, String> {
    let scoped_extract = validate_app_scoped_path(Path::new(&extract_dir))?;
    let changes_path = scoped_extract.join("changes.json");

    if !changes_path.exists() {
        return Ok(None);
    }

    let content = std::fs::read_to_string(&changes_path)
        .map_err(|e| format!("无法读取 changes.json: {}", e))?;

    let changes: ChangesJson =
        serde_json::from_str(&content).map_err(|e| format!("无法解析 changes.json: {}", e))?;

    Ok(Some(changes))
}

/// 递归清理目录内容，逐个删除文件和空目录，返回 (成功数, 失败数)
pub fn cleanup_dir_contents(dir: &std::path::Path) -> (usize, usize) {
    let mut deleted = 0;
    let mut failed = 0;

    if let Ok(entries) = std::fs::read_dir(dir) {
        for entry in entries.flatten() {
            let path = entry.path();
            if path.is_dir() {
                // 递归清理子目录
                let (d, f) = cleanup_dir_contents(&path);
                deleted += d;
                failed += f;
                // 尝试删除空目录
                if std::fs::remove_dir(&path).is_ok() {
                    deleted += 1;
                }
            } else {
                // 删除文件
                match std::fs::remove_file(&path) {
                    Ok(()) => deleted += 1,
                    Err(_) => failed += 1,
                }
            }
        }
    }

    // 尝试删除根目录本身
    let _ = std::fs::remove_dir(dir);

    (deleted, failed)
}

/// 将文件或目录移动到程序目录下的 cache/old 文件夹，处理重名冲突
/// 供前端调用，统一文件移动逻辑
#[tauri::command]
pub fn move_file_to_old(file_path: String) -> Result<(), String> {
    let scoped = validate_strict_child_of_app_roots(Path::new(&file_path))?;
    move_to_old_folder(&scoped)
}

/// 将文件或目录移动到数据目录下的 cache/old 文件夹，处理重名冲突（内部函数）
/// Windows/Linux 的数据目录就是程序目录；macOS 在 ~/Library/Application Support/MXU，
/// 这样备份不会留在 .app 里破坏签名。
pub fn move_to_old_folder(source: &std::path::Path) -> Result<(), String> {
    if std::fs::symlink_metadata(source).is_err() {
        return Ok(());
    }

    let old_dir = get_app_data_dir()?.join("cache").join("old");

    // 在移动前先尝试清理 old 目录，避免同名文件冲突
    if old_dir.exists() {
        // 1. 尝试删除整个目录
        if std::fs::remove_dir_all(&old_dir).is_err() {
            // 2. 如果失败，遍历删除里面每个文件/子目录
            let (deleted, failed) = cleanup_dir_contents(&old_dir);
            if deleted > 0 || failed > 0 {
                info!(
                    "Cleanup cache/old before move: {} deleted, {} failed",
                    deleted, failed
                );
            }
        }
    }

    // 确保目录存在（刚删掉的话需要重新创建）
    std::fs::create_dir_all(&old_dir)
        .map_err(|e| format!("无法创建 old 目录 [{}]: {}", old_dir.display(), e))?;

    let file_name = source
        .file_name()
        .ok_or_else(|| format!("无法获取文件名: {}", source.display()))?;

    let mut dest = old_dir.join(file_name);

    // 如果目标仍然存在（清理没删掉），添加 .bak001 等后缀
    if dest.exists() {
        let base_name = file_name.to_string_lossy();
        for i in 1..=999 {
            let new_name = format!("{}.bak{:03}", base_name, i);
            dest = old_dir.join(&new_name);
            if !dest.exists() {
                break;
            }
        }
        // 如果 999 个备份都存在，覆盖最后的
    }

    // 执行移动（重命名）
    std::fs::rename(source, &dest).map_err(|e| {
        format!(
            "无法移动 [{}] -> [{}]: {}",
            source.display(),
            dest.display(),
            e
        )
    })?;

    info!("Moved to old: {} -> {}", source.display(), dest.display());
    Ok(())
}

/// 删除文件或目录（目录递归删除）
fn remove_path(path: &std::path::Path) -> std::io::Result<()> {
    if path.is_dir() {
        std::fs::remove_dir_all(path)
    } else {
        std::fs::remove_file(path)
    }
}

/// 应用增量更新：将 deleted 中的文件移动到 old 文件夹，然后复制新文件
/// 即使移动旧文件失败，也会继续复制新文件，确保程序可用
#[tauri::command]
pub fn apply_incremental_update(
    extract_dir: String,
    target_dir: String,
    deleted_files: Vec<String>,
    deleted_dirs: Option<Vec<String>>,
) -> Result<(), String> {
    info!("apply_incremental_update called");
    info!("extract_dir: {}, target_dir: {}", extract_dir, target_dir);
    info!("deleted_files: {:?}", deleted_files);

    let scoped_extract = validate_app_scoped_path(Path::new(&extract_dir))?;
    let scoped_target = validate_app_scoped_path(Path::new(&target_dir))?;
    let target_path = scoped_target.as_path();
    // Validate all declared paths before mutating the installation, including
    // directories supplied by MirrorChyan's incremental manifest.
    let changes = check_changes_json(scoped_extract.to_string_lossy().into_owned())?
        .ok_or_else(|| "增量包缺少 changes.json".to_string())?;
    for name in changes
        .added
        .iter()
        .chain(&changes.modified)
        .chain(&changes.deleted)
        .chain(&changes.added_dir)
        .chain(&changes.deleted_dir)
    {
        checked_join(target_path, name)?;
    }
    let removed: Vec<_> = deleted_files
        .into_iter()
        .chain(deleted_dirs.unwrap_or_default())
        .map(|name| checked_join(target_path, &name))
        .collect::<Result<_, _>>()?;
    let mut move_errors: Vec<String> = Vec::new();

    // 1. 尝试将 deleted 中列出的文件移动到 old 文件夹（失败时兜底直接删除）
    for file_path in removed {
        if file_path.exists() {
            if let Err(e) = move_to_old_folder(&file_path) {
                warn!("移动旧文件失败（将继续更新）: {}", e);
                move_errors.push(e);
                // 兜底：即使无法备份到 old，也要确保 deleted 文件被删除
                let remove_result = remove_path(&file_path);
                if let Err(remove_err) = remove_result {
                    warn!(
                        "兜底删除失败（可能残留旧文件）: {} -> {}",
                        file_path.display(),
                        remove_err
                    );
                } else {
                    info!("已兜底删除 deleted 文件: {}", file_path.display());
                }
            }
        }
    }

    // Empty added directories may exist only in the manifest.
    for name in &changes.added_dir {
        let path = checked_join(target_path, name)?;
        std::fs::create_dir_all(&path)
            .map_err(|error| format!("无法创建更新目录 {}：{error}", path.display()))?;
    }

    // 2. 复制新包内容到目标目录（覆盖）- 这一步必须执行
    copy_dir_contents(&scoped_extract, target_path, Some(&["changes.json"]))?;

    if !move_errors.is_empty() {
        info!(
            "apply_incremental_update completed with {} move warnings",
            move_errors.len()
        );
    } else {
        info!("apply_incremental_update success");
    }
    Ok(())
}

/// 应用全量更新：将与新包根目录同名的文件夹/文件移动到 old 文件夹，然后复制新文件
/// 即使移动旧文件失败，也会继续复制新文件，确保程序可用
#[tauri::command]
pub fn apply_full_update(extract_dir: String, target_dir: String) -> Result<(), String> {
    info!("apply_full_update called");
    info!("extract_dir: {}, target_dir: {}", extract_dir, target_dir);

    let scoped_extract = validate_app_scoped_path(Path::new(&extract_dir))?;
    let scoped_target = validate_app_scoped_path(Path::new(&target_dir))?;

    // The macOS archive wraps the program in MaaNikki.app. Replace the whole
    // installed bundle so its Info.plist, launcher and signature stay in step.
    if let Some(installed) = replace_macos_bundle(&scoped_extract, &scoped_target)? {
        info!("apply_full_update replaced app bundle: {}", installed.display());
        return Ok(());
    }
    // Otherwise (not running from a bundle) install the bundle's program folder.
    let extract_path = macos_bundle_payload(&scoped_extract).unwrap_or(scoped_extract);
    let target_path = scoped_target.as_path();
    let mut move_errors: Vec<String> = Vec::new();

    // 1. 获取解压目录中的根级条目
    let entries: Vec<_> = std::fs::read_dir(&extract_path)
        .map_err(|e| format!("无法读取解压目录: {}", e))?
        .filter_map(|e| e.ok())
        .collect();

    // 2. 尝试将目标目录中与新包同名的文件/文件夹移动到 old 文件夹（失败不阻断）
    for entry in &entries {
        let name = entry.file_name();
        let target_item = target_path.join(&name);

        // 跳过 changes.json
        if name == "changes.json" {
            continue;
        }

        if target_item.exists() {
            if let Err(e) = move_to_old_folder(&target_item) {
                warn!("移动旧文件失败（将继续更新）: {}", e);
                move_errors.push(e);
                // 兜底：全量更新若无法备份旧目录，直接删除后再复制，避免残留已移除文件
                if let Err(remove_err) = remove_path(&target_item) {
                    warn!(
                        "全量更新兜底删除失败（可能残留旧文件）: {} -> {}",
                        target_item.display(),
                        remove_err
                    );
                } else {
                    info!("全量更新已兜底删除旧条目: {}", target_item.display());
                }
            }
        }
    }

    // 3. 复制新包内容到目标目录 - 这一步必须执行
    copy_dir_contents(&extract_path, target_path, Some(&["changes.json"]))?;

    if !move_errors.is_empty() {
        info!(
            "apply_full_update completed with {} move warnings",
            move_errors.len()
        );
    } else {
        info!("apply_full_update success");
    }
    Ok(())
}

/// Return `<X>.app/Contents/Resources/app` when the extracted archive is a macOS app bundle.
#[cfg(target_os = "macos")]
fn macos_bundle_payload(extract: &std::path::Path) -> Option<std::path::PathBuf> {
    std::fs::read_dir(extract)
        .ok()?
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        .filter(|p| p.extension().is_some_and(|ext| ext == "app"))
        .map(|p| p.join("Contents").join("Resources").join("app"))
        .find(|p| p.is_dir())
}

/// Swap the installed `.app` that contains `target_dir` for the `.app` in the
/// extracted archive. Returns `Ok(None)` when either side is not a bundle.
#[cfg(target_os = "macos")]
fn replace_macos_bundle(
    extract: &std::path::Path,
    target_dir: &std::path::Path,
) -> Result<Option<std::path::PathBuf>, String> {
    let Some(new_app) = macos_bundle_payload(extract)
        .and_then(|p| p.ancestors().nth(3).map(|a| a.to_path_buf()))
    else {
        return Ok(None);
    };
    // target_dir is <installed>.app/Contents/Resources/app
    let installed = match target_dir.canonicalize() {
        Ok(p) => p,
        Err(_) => target_dir.to_path_buf(),
    };
    let Some(app) = installed.ancestors().nth(3).map(|a| a.to_path_buf()) else {
        return Ok(None);
    };
    let is_bundle = app.extension().is_some_and(|e| e == "app")
        && installed.ends_with("Contents/Resources/app");
    if !is_bundle {
        return Ok(None);
    }
    let parent = app.parent().ok_or("无法确定程序所在目录")?;
    let name = app.file_name().ok_or("无法确定程序名称")?.to_string_lossy();

    // 1. Stage the new bundle beside the installed one.
    let staging = parent.join(format!(".{name}.updating"));
    if std::fs::symlink_metadata(&staging).is_ok() {
        std::fs::remove_dir_all(&staging)
            .map_err(|e| format!("无法清理旧的临时程序 [{}]: {}", staging.display(), e))?;
    }
    if std::fs::rename(&new_app, &staging).is_err() {
        copy_dir_recursive(&new_app, &staging)?;
    }

    // 2. Move the installed bundle out to the data folder as a backup.
    let backup_dir = get_app_data_dir()?.join("cache").join("old-app");
    let backup = backup_dir.join(name.as_ref() as &str);
    let _ = std::fs::remove_dir_all(&backup);
    std::fs::create_dir_all(&backup_dir)
        .map_err(|e| format!("无法创建备份目录 [{}]: {}", backup_dir.display(), e))?;
    let backed_up = std::fs::rename(&app, &backup).is_ok();
    if !backed_up {
        // Different volume: keep no backup rather than copying the whole bundle.
        warn!("无法把旧程序移到备份目录，将直接替换: {}", app.display());
        std::fs::remove_dir_all(&app).map_err(|e| {
            let _ = std::fs::remove_dir_all(&staging);
            format!("无法移除旧程序 [{}]: {}", app.display(), e)
        })?;
    }

    // 3. Put the new bundle in place; restore the old one if that fails.
    if let Err(e) = std::fs::rename(&staging, &app) {
        if backed_up {
            let _ = std::fs::rename(&backup, &app);
        }
        return Err(format!("无法安装新程序 [{}]: {}", app.display(), e));
    }
    Ok(Some(app))
}

#[cfg(not(target_os = "macos"))]
fn replace_macos_bundle(
    _extract: &std::path::Path,
    _target_dir: &std::path::Path,
) -> Result<Option<std::path::PathBuf>, String> {
    Ok(None)
}

#[cfg(not(target_os = "macos"))]
fn macos_bundle_payload(_extract: &std::path::Path) -> Option<std::path::PathBuf> {
    None
}

/// 复制单个文件，先尝试将目标文件移动到 old 目录再复制
/// 如果移动失败，直接尝试覆盖（确保新文件能被复制）
fn copy_file_with_move_old(src: &std::path::Path, dst: &std::path::Path) -> Result<(), String> {
    if std::fs::symlink_metadata(dst).is_ok_and(|m| m.file_type().is_symlink()) {
        let _ = std::fs::remove_file(dst);
    }
    // 如果目标文件存在，先尝试移动到 old 目录
    if dst.exists() {
        if let Err(e) = move_to_old_folder(dst) {
            warn!("移动旧文件到 old 目录失败，将直接覆盖: {}", e);
            // 移动失败时，尝试直接删除旧文件以便覆盖
            if let Err(del_err) = std::fs::remove_file(dst) {
                warn!("删除旧文件也失败: {}，尝试直接覆盖", del_err);
            }
        }
    }

    // 复制新文件
    std::fs::copy(src, dst).map_err(|e| {
        format!(
            "无法复制文件 [{}] -> [{}]: {}",
            src.display(),
            dst.display(),
            e
        )
    })?;

    Ok(())
}

/// Copy one directory entry without following symlinks: links are recreated as links.
fn copy_entry(
    entry: &std::fs::DirEntry,
    src: &std::path::Path,
    dst: &std::path::Path,
) -> Result<(), String> {
    let file_type = entry
        .file_type()
        .map_err(|e| format!("无法读取文件类型 [{}]: {}", src.display(), e))?;
    if file_type.is_symlink() {
        return copy_symlink(src, dst);
    }
    if file_type.is_dir() {
        copy_dir_recursive(src, dst)
    } else {
        copy_file_with_move_old(src, dst)
    }
}

#[cfg(unix)]
fn copy_symlink(src: &std::path::Path, dst: &std::path::Path) -> Result<(), String> {
    let target = std::fs::read_link(src)
        .map_err(|e| format!("无法读取链接 [{}]: {}", src.display(), e))?;
    if let Ok(meta) = std::fs::symlink_metadata(dst) {
        if meta.is_dir() {
            if let Err(e) = move_to_old_folder(dst) {
                warn!("移动旧目录失败，将直接删除: {}", e);
                let _ = std::fs::remove_dir_all(dst);
            }
        } else {
            let _ = std::fs::remove_file(dst);
        }
    }
    std::os::unix::fs::symlink(&target, dst)
        .map_err(|e| format!("无法创建链接 [{}]: {}", dst.display(), e))
}

#[cfg(not(unix))]
fn copy_symlink(src: &std::path::Path, dst: &std::path::Path) -> Result<(), String> {
    if src.is_dir() {
        copy_dir_recursive(src, dst)
    } else {
        copy_file_with_move_old(src, dst)
    }
}

/// 递归复制目录内容（不包含根目录本身）
fn copy_dir_contents(src_path: &Path, dst_path: &Path, skip_files: Option<&[&str]>) -> Result<(), String> {
    // 确保目标目录存在
    std::fs::create_dir_all(dst_path)
        .map_err(|e| format!("无法创建目录 [{}]: {}", dst_path.display(), e))?;

    for entry in std::fs::read_dir(src_path)
        .map_err(|e| format!("无法读取目录 [{}]: {}", src_path.display(), e))?
    {
        let entry = entry.map_err(|e| format!("无法读取目录条目: {}", e))?;
        let file_name = entry.file_name();
        let file_name_str = file_name.to_string_lossy();

        // 检查是否需要跳过
        if let Some(skip) = skip_files {
            if skip.iter().any(|s| *s == file_name_str) {
                continue;
            }
        }

        let src_item = entry.path();
        let dst_item = dst_path.join(&file_name);
        copy_entry(&entry, &src_item, &dst_item)?;
    }

    Ok(())
}

/// 递归复制整个目录
fn copy_dir_recursive(src: &std::path::Path, dst: &std::path::Path) -> Result<(), String> {
    std::fs::create_dir_all(dst).map_err(|e| format!("无法创建目录 [{}]: {}", dst.display(), e))?;

    for entry in
        std::fs::read_dir(src).map_err(|e| format!("无法读取目录 [{}]: {}", src.display(), e))?
    {
        let entry = entry.map_err(|e| format!("无法读取目录条目: {}", e))?;
        let src_item = entry.path();
        let dst_item = dst.join(entry.file_name());
        copy_entry(&entry, &src_item, &dst_item)?;
    }

    Ok(())
}

/// 更新完成后清理残留产物：
/// 1. 删除 target_dir/changes.json（增量包标识，更新后无需保留）
/// 2. 删除 cache_dir 下所有 *.downloading 临时文件
#[tauri::command]
pub fn cleanup_update_artifacts(target_dir: String, cache_dir: String) -> Result<(), String> {
    let scoped_target = validate_app_scoped_path(Path::new(&target_dir))?;
    let scoped_cache = validate_app_scoped_path(Path::new(&cache_dir))?;

    // 删除 target_dir/changes.json
    let changes_path = scoped_target.join("changes.json");
    if changes_path.exists() {
        match std::fs::remove_file(&changes_path) {
            Ok(()) => info!("已删除 changes.json: {}", changes_path.display()),
            Err(e) => warn!("删除 changes.json 失败（忽略）: {}", e),
        }
    }

    // 删除 cache_dir 下所有 *.downloading 文件
    if scoped_cache.exists() {
        if let Ok(entries) = std::fs::read_dir(&scoped_cache) {
            for entry in entries.flatten() {
                let path = entry.path();
                if std::fs::symlink_metadata(&path).is_ok_and(|m| m.file_type().is_file()) {
                    let name = path.file_name().unwrap_or_default().to_string_lossy();
                    if name.ends_with(".downloading") {
                        match std::fs::remove_file(&path) {
                            Ok(()) => info!("已删除临时下载文件: {}", path.display()),
                            Err(e) => warn!("删除临时下载文件失败（忽略）: {}", e),
                        }
                    }
                }
            }
        }
    }

    Ok(())
}

/// 清理临时解压目录
#[tauri::command]
pub fn cleanup_extract_dir(extract_dir: String) -> Result<(), String> {
    info!("cleanup_extract_dir: {}", extract_dir);

    let scoped = validate_strict_child_of_app_roots(Path::new(&extract_dir))?;
    if scoped.exists() {
        std::fs::remove_dir_all(&scoped)
            .map_err(|e| format!("无法清理目录 [{}]: {}", extract_dir, e))?;
    }

    Ok(())
}

/// 严格校验兜底版本号：`^[A-Za-z0-9._-]{1,64}$`，禁止 `..`、`/`、`\` 与前导 `.`。
fn validate_fallback_version(new_version: &str) -> Result<String, String> {
    if new_version.is_empty()
        || new_version.len() > 64
        || new_version.starts_with('.')
        || new_version.contains("..")
        || new_version.contains('/')
        || new_version.contains('\\')
        || !new_version
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
    {
        return Err(format!("无效的版本号: {}", new_version));
    }

    let trimmed = new_version.trim_start_matches('v');
    if trimmed.is_empty() || trimmed.starts_with('.') || trimmed.contains("..") {
        return Err(format!("无效的版本号: {}", new_version));
    }

    let folder_name = format!("v{}", trimmed);
    let mut comps = Path::new(&folder_name).components();
    match (comps.next(), comps.next()) {
        (Some(Component::Normal(_)), None) => Ok(folder_name),
        _ => Err(format!("无效的版本目录名: {}", folder_name)),
    }
}

/// 在规范化后的 `target_path` 下安全解析兜底目录，确保其一定是 `target_path` 的直接子目录。
fn resolve_fallback_dir(target_path: &Path, new_version: &str) -> Result<PathBuf, String> {
    let version_folder_name = validate_fallback_version(new_version)?;
    let canonical_target = canonicalize_with_nonexistent_tail(target_path)?;

    let mut final_fallback_dir = canonical_target.join(&version_folder_name);
    let mut suffix = 0u32;
    while final_fallback_dir.exists() {
        suffix += 1;
        if suffix > 9999 {
            return Err("兜底目录数量超过上限".into());
        }
        final_fallback_dir = canonical_target.join(format!("{}-{}", version_folder_name, suffix));
    }

    if final_fallback_dir.parent() != Some(canonical_target.as_path()) {
        return Err("兜底目录路径校验失败".into());
    }
    Ok(final_fallback_dir)
}

/// 兜底更新：当正常更新失败时，将新文件解压到 v版本号 文件夹
/// 并复制 config 文件夹，让用户可以临时使用新版本
#[tauri::command]
pub fn fallback_update(
    extract_dir: String,
    target_dir: String,
    new_version: String,
) -> Result<String, String> {
    info!(
        "fallback_update called: extract_dir={}, target_dir={}, new_version={}",
        extract_dir, target_dir, new_version
    );

    let scoped_extract = validate_app_scoped_path(Path::new(&extract_dir))?;
    let scoped_target = validate_app_scoped_path(Path::new(&target_dir))?;
    let final_fallback_dir = resolve_fallback_dir(&scoped_target, &new_version)?;

    info!("创建兜底目录: {}", final_fallback_dir.display());

    // 创建兜底目录
    std::fs::create_dir_all(&final_fallback_dir).map_err(|e| format!("无法创建兜底目录: {}", e))?;

    // 复制解压的新文件到兜底目录
    copy_dir_contents(&scoped_extract, &final_fallback_dir, Some(&["changes.json"]))?;

    // 复制 config 文件夹（如果存在）
    let config_src = scoped_target.join("config");
    if config_src.exists() {
        let config_dst = final_fallback_dir.join("config");
        if let Err(e) = copy_dir_recursive(&config_src, &config_dst) {
            warn!("复制 config 文件夹失败: {}", e);
        } else {
            info!("已复制 config 文件夹到兜底目录");
        }
    }

    let result_path = final_fallback_dir.to_string_lossy().into_owned();
    info!("fallback_update success: {}", result_path);

    Ok(result_path)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn unique_temp_dir(label: &str) -> PathBuf {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "maanikki-update-test-{}-{}-{}",
            label,
            std::process::id(),
            nanos
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn fallback_update_rejects_path_traversal_and_invalid_versions() {
        let root = unique_temp_dir("fallback");

        for bad in [
            "../evil",
            "v../../pwn",
            "..\\evil",
            "1.0.0/sub",
            "1.0.0\\sub",
            ".hidden",
            "v..1",
            "v",
            "",
            "v.1.2.3",
            "1.2.3;rm -rf /",
            &"a".repeat(65),
        ] {
            assert!(
                resolve_fallback_dir(&root, bad).is_err(),
                "expected rejection for version: {bad:?}"
            );
        }

        let resolved = resolve_fallback_dir(&root, "1.2.3-beta.1").expect("valid version");
        let canonical_root = std::fs::canonicalize(&root).unwrap();
        assert_eq!(resolved.parent(), Some(canonical_root.as_path()));
        assert_eq!(
            resolved.file_name().and_then(|n| n.to_str()),
            Some("v1.2.3-beta.1")
        );

        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn extract_zip_rejects_symlinks_and_bombs() {
        let root = unique_temp_dir("zip");

        // 1. Symlink entry must be rejected
        let symlink_zip = root.join("symlink.zip");
        {
            let file = std::fs::File::create(&symlink_zip).unwrap();
            let mut writer = zip::ZipWriter::new(file);
            writer
                .add_symlink("evil_link", "/etc/passwd", zip::write::SimpleFileOptions::default())
                .unwrap();
            writer.finish().unwrap();
        }
        let dest_symlink = root.join("out_symlink");
        assert!(extract_zip_file_with_limits(&symlink_zip, &dest_symlink, 100, 1024 * 1024).is_err());

        // 2. Entry count bomb must be rejected
        let count_zip = root.join("count_bomb.zip");
        {
            let file = std::fs::File::create(&count_zip).unwrap();
            let mut writer = zip::ZipWriter::new(file);
            let opts = zip::write::SimpleFileOptions::default();
            for i in 0..5 {
                writer.start_file(format!("file_{i}.txt"), opts).unwrap();
                writer.write_all(b"hi").unwrap();
            }
            writer.finish().unwrap();
        }
        let dest_count = root.join("out_count");
        assert!(extract_zip_file_with_limits(&count_zip, &dest_count, 3, 1024 * 1024).is_err());

        // 3. Uncompressed byte bomb must be rejected
        let size_zip = root.join("size_bomb.zip");
        {
            let file = std::fs::File::create(&size_zip).unwrap();
            let mut writer = zip::ZipWriter::new(file);
            let opts = zip::write::SimpleFileOptions::default();
            writer.start_file("big.bin", opts).unwrap();
            writer.write_all(&vec![b'A'; 4096]).unwrap();
            writer.finish().unwrap();
        }
        let dest_size = root.join("out_size");
        assert!(extract_zip_file_with_limits(&size_zip, &dest_size, 100, 1024).is_err());

        // 4. Valid zip succeeds
        let dest_ok = root.join("out_ok");
        assert!(extract_zip_file_with_limits(&size_zip, &dest_ok, 100, 8192).is_ok());
        assert_eq!(std::fs::read(dest_ok.join("big.bin")).unwrap().len(), 4096);

        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn extract_tar_gz_rejects_symlinks_traversal_and_bombs() {
        let root = unique_temp_dir("tar");

        // Helper to create a .tar.gz archive via callback
        let make_tar_gz = |path: &Path, build: &dyn Fn(&mut tar::Builder<flate2::write::GzEncoder<std::fs::File>>)| {
            let file = std::fs::File::create(path).unwrap();
            let enc = flate2::write::GzEncoder::new(file, flate2::Compression::default());
            let mut builder = tar::Builder::new(enc);
            build(&mut builder);
            let enc = builder.into_inner().unwrap();
            enc.finish().unwrap();
        };

        // 1. Symlink entry rejected
        let sym_tar = root.join("symlink.tar.gz");
        make_tar_gz(&sym_tar, &|builder| {
            let mut header = tar::Header::new_gnu();
            header.set_entry_type(tar::EntryType::Symlink);
            header.set_size(0);
            header.set_mode(0o777);
            builder.append_link(&mut header, "bad_link", "/etc/passwd").unwrap();
        });
        assert!(extract_tar_gz_with_limits(&sym_tar, &root.join("out_sym"), 100, 1024 * 1024).is_err());

        // 2. Hardlink entry rejected
        let hard_tar = root.join("hardlink.tar.gz");
        make_tar_gz(&hard_tar, &|builder| {
            let mut header = tar::Header::new_gnu();
            header.set_entry_type(tar::EntryType::Link);
            header.set_size(0);
            header.set_mode(0o644);
            builder.append_link(&mut header, "hard_link", "other.txt").unwrap();
        });
        assert!(extract_tar_gz_with_limits(&hard_tar, &root.join("out_hard"), 100, 1024 * 1024).is_err());

        // 2b. Path traversal entry rejected
        let trav_tar = root.join("traversal.tar.gz");
        make_tar_gz(&trav_tar, &|builder| {
            let payload = b"evil";
            let mut header = tar::Header::new_gnu();
            header.set_entry_type(tar::EntryType::Regular);
            header.set_size(payload.len() as u64);
            header.set_mode(0o644);
            let name = b"../escape.txt";
            header.as_mut_bytes()[..name.len()].copy_from_slice(name);
            header.set_cksum();
            builder.append(&header, &payload[..]).unwrap();
        });
        assert!(extract_tar_gz_with_limits(&trav_tar, &root.join("out_trav"), 100, 1024 * 1024).is_err());

        // 3. Size bomb rejected
        let bomb_tar = root.join("bomb.tar.gz");
        make_tar_gz(&bomb_tar, &|builder| {
            let payload = vec![b'B'; 4096];
            let mut header = tar::Header::new_gnu();
            header.set_entry_type(tar::EntryType::Regular);
            header.set_size(payload.len() as u64);
            header.set_mode(0o644);
            header.set_cksum();
            builder.append_data(&mut header, "nested/payload.bin", &payload[..]).unwrap();
        });
        assert!(extract_tar_gz_with_limits(&bomb_tar, &root.join("out_bomb"), 100, 1024).is_err());

        // 4. Entry count bomb rejected
        let count_tar = root.join("count.tar.gz");
        make_tar_gz(&count_tar, &|builder| {
            for i in 0..5 {
                let data = b"ok";
                let mut header = tar::Header::new_gnu();
                header.set_entry_type(tar::EntryType::Regular);
                header.set_size(data.len() as u64);
                header.set_mode(0o644);
                header.set_cksum();
                builder.append_data(&mut header, format!("f_{i}.txt"), &data[..]).unwrap();
            }
        });
        assert!(extract_tar_gz_with_limits(&count_tar, &root.join("out_count"), 3, 1024 * 1024).is_err());

        // 5. Valid tar.gz succeeds
        let dest_ok = root.join("out_ok");
        assert!(extract_tar_gz_with_limits(&bomb_tar, &dest_ok, 100, 8192).is_ok());
        assert_eq!(std::fs::read(dest_ok.join("nested/payload.bin")).unwrap().len(), 4096);

        let _ = std::fs::remove_dir_all(&root);
    }
}
