"""Local Git history and synthetic publication proofs for release tests."""

import hashlib


def write_release_pair(root, updater):
    git = updater.Git(updater.git_environment("fixture", str(root)))
    git.run(root, "init", "--initial-branch=main")
    (root / ".gitignore").write_text("/.cache/\n")
    (root / "go.mod").write_text("module release-fixture\n")
    (root / ".dockerignore").write_text(".git\n")
    (root / "containers").mkdir()
    (root / "containers/base-images.json").write_text("{}\n")
    for service in updater.SERVICES:
        service_dir = root / "services" / service
        service_dir.mkdir(parents=True)
        (service_dir / "Dockerfile").write_text("FROM scratch\n")
    git.run(root, "add", ".")
    git.run(root, "commit", "-m", "Fixture application source")

    stages = {}
    proofs = {
        "baseline": "2026-11-25-image-publishing/ghcr",
        "released": "2026-11-25-reference-automation/remote-03",
    }
    prefix = "ghcr.io/amovingman/helmsman"
    for label, directory in proofs.items():
        (root / "go.mod").write_text(f"module release-fixture-{label}\n")
        git.run(root, "add", "go.mod")
        git.run(root, "commit", "-m", f"Fixture {label} build inputs")
        source = git.text(root, "rev-parse", "HEAD")
        inputs = updater.build_inputs(root)
        tag = f"sha-{source}-amd64"
        images = []
        for service in updater.SERVICES:
            repository = f"{prefix}-{service}"
            digest = "sha256:" + hashlib.sha256(f"{label}:{service}:image".encode()).hexdigest()
            config_digest = "sha256:" + hashlib.sha256(f"{label}:{service}:config".encode()).hexdigest()
            images.append({
                "service": service,
                "localReference": f"helmsman-publication/{label}/{service}:candidate",
                "repository": repository,
                "tagReference": f"{repository}:{tag}",
                "reference": f"{repository}@{digest}",
                "digest": digest,
                "configDigest": config_digest,
            })
        release = {
            "schemaVersion": 1,
            "status": "published",
            "runId": label,
            "platform": "linux/amd64",
            "repositoryPrefix": prefix,
            "source": {"gitSha": source, "dirty": False, **inputs},
            "buildInputs": {"revision": source, **inputs},
            "tag": tag,
            "images": images,
        }
        output = root / "docs/evidence" / directory
        manifest = output / "publish/release.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(updater.serialize(release))
        manifest_hash = hashlib.sha256(manifest.read_bytes()).hexdigest()
        proof = {
            "status": "passed",
            "pull": True,
            "manifestSha256": manifest_hash,
            **{key: release[key] for key in ("source", "platform", "repositoryPrefix", "tag")},
            "initiallyAbsentReferences": [image["reference"] for image in images],
            "verifiedImages": [
                {
                    "service": image["service"],
                    "reference": image["reference"],
                    "repositoryDigest": image["reference"],
                    "configDigest": image["configDigest"],
                }
                for image in images
            ],
        }
        proof_file = output / "pull/verification/result.json"
        proof_file.parent.mkdir(parents=True)
        proof_file.write_text(updater.serialize(proof))
        updater.prepare_updates(root, release, manifest_hash, updater.SERVICES, git)
        git.run(root, "add", "deploy")
        git.run(root, "commit", "-m", f"Fixture {label} deployment references")
        stages[label] = (source, git.text(root, "rev-parse", "HEAD"))
    return stages
