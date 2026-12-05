# CPU OpenMVS build notes

Follow the [OpenMVS build instructions](https://github.com/cdcseacave/openMVS/wiki/Building).
Use a separate source and build directory and record the OpenMVS and vcglib revisions, build
flags, dependency versions and checksums. Install the four CLI executables together. Typical
configuration for a CPU build:

```text
-DCMAKE_BUILD_TYPE=Release
-DCMAKE_PREFIX_PATH=<dependency-prefix>
-DVCG_ROOT=<vcglib-source>
-DOpenMVS_USE_CUDA=OFF
-DOpenMVS_USE_OPENGL=OFF
-DOpenMVS_USE_PYTHON=OFF
-DOpenMVS_USE_BREAKPAD=OFF
-DOpenMVS_ENABLE_TESTS=OFF
-DCMAKE_EXPORT_NO_PACKAGE_REGISTRY=ON
```

For [OpenMVS 2.3.0](https://github.com/cdcseacave/openMVS/tree/v2.3.0), CMake 4 may need
`-DCMAKE_POLICY_VERSION_MINIMUM=3.5`. Use matching compiler and dependency versions. The
legacy GCC 15/CGAL build required `-DCMAKE_CXX_FLAGS=-Wno-template-body` for the older CGAL
headers. If a dependency prefix contains the zlib runtime only, obtain headers matching its
zlib release and pass `ZLIB_INCLUDE_DIR` and `ZLIB_LIBRARY_RELEASE` explicitly. Choose a build
worker count based on the available RAM. Verify the four executables with `-h` from a scratch
directory because OpenMVS can create logs in its working directory.

## Single-atlas OBJ export

OpenMVS 2.3.0 can access an empty face texture index array when exporting a mesh with a single
texture atlas. Use an upstream version with the
[fixed OBJ exporter](https://github.com/cdcseacave/openMVS/blob/v2.4.0/libs/MVS/Mesh.cpp), or
backport the guard in `Mesh::SaveOBJ` so it indexes `faceTexindices` only when the array is
nonempty. Record the base commit and patch hash and preserve the upstream licensing and notices
when managing a patched OpenMVS build.
