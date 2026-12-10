/* Compatibility shim named libopenblas.so.0 for a tree that ships the netlib
 * reference BLAS/LAPACK instead of OpenBLAS.
 *
 * VisionWorkbench (FileIO/FileUtils.cc, init_blas) declares
 * openblas_set_num_threads() itself and calls it with 1, so every VW and ASP
 * tool has a hard DT_NEEDED on libopenblas.so.0 and an undefined reference
 * that BIND_NOW must satisfy. This library provides that one symbol as a
 * no-op (netlib is single-threaded anyway) and declares libblas.so.3,
 * libcblas.so.3 and liblapack.so.3 as its own dependencies, so the BLAS and
 * LAPACK symbols the consumers need resolve from those through the global
 * symbol scope. No consumer has to be re-linked or patched.
 *
 * build: cc -O2 -shared -fPIC -Wl,-soname,libopenblas.so.0 -o libopenblas.so.0 \
 *           openblas_shim.c -L NETLIB/lib -Wl,--no-as-needed -llapack -lcblas -lblas
 */
void openblas_set_num_threads(int num_threads) { (void)num_threads; }
int  openblas_get_num_threads(void) { return 1; }
