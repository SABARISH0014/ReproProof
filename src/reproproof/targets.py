"""Pinned Python and Node targets shared by the probe and job service."""

from reproproof.contracts import TargetSpec
from reproproof.environment import PINNED_IMAGE

PYTHON_REPOSITORY = "python"
PYTHON_RUNTIME = "python 3.12"
# S4 Python base manifests and the S5 emulated Python runner manifest.
PYTHON_DIGESTS = {
    "amd64": "sha256:4a68d3169325c47e1bafbb86425220f03fbdff6f079a419e8d39407183288217",
    "arm64": "sha256:d85015f061f0c189e6cc615135bf107d344b9eedcfaaf9d13c45aca0377c6a35",
    "ppc64le": "sha256:916d9f5fca009a95d591ee72fb758d75758923ae9fac57df3899b08eec73cfb4",
}

NODE_REPOSITORY = "node"
NODE_RUNTIME = "node 26"
# The Node 26.15.0 images of the golden cases.
NODE_DIGESTS = {
    "arm64": "sha256:a0e1c1ed992a6d4cd095b532032e594cc2f8429fafc572762afcc6e30194ada0",
    "ppc64le": "sha256:d982b7e739e5215a0adea645903eed36a7aefc0ace2dbca88be8670ed9f6ba15",
}


def python_image(cpu: str) -> str:
    digest = PYTHON_DIGESTS.get(cpu)
    if digest is None:
        raise ValueError("No pinned Python image for this target; supply --image")
    return f"{PYTHON_REPOSITORY}@{digest}"


def resolve_python_target(
    platform: str, image: str | None = None
) -> tuple[TargetSpec, str]:
    os_name, separator, cpu = platform.partition("/")
    if (
        os_name != "linux"
        or not separator
        or cpu not in {"amd64", "arm64", "ppc64le", "riscv64", "s390x"}
    ):
        raise ValueError("Unknown Python target; expected linux/ARCH")
    image = python_image(cpu) if image is None else image
    if len(image) > 256 or not PINNED_IMAGE.fullmatch(image):
        raise ValueError("--image requires a digest-pinned repository@sha256 reference")
    return TargetSpec(os="linux", cpu=cpu, runtime=PYTHON_RUNTIME, abi="any"), image


def resolve_node_target(
    platform: str, image: str | None = None
) -> tuple[TargetSpec, str]:
    os_name, _, cpu = platform.partition("/")
    if os_name != "linux" or cpu not in {"amd64", "arm64", "ppc64le", "s390x"}:
        raise ValueError("No Node target; expected linux/ARCH")
    if image is None:
        digest = NODE_DIGESTS.get(cpu)
        if digest is None:
            raise ValueError("No pinned Node image for this target; supply --image")
        image = f"{NODE_REPOSITORY}@{digest}"
    if len(image) > 256 or not PINNED_IMAGE.fullmatch(image):
        raise ValueError("--image requires a digest-pinned repository@sha256 reference")
    return TargetSpec(os="linux", cpu=cpu, runtime=NODE_RUNTIME, abi="any"), image
