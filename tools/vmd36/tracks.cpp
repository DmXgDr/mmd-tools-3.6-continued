
// SPDX-License-Identifier: GPL-3.0-or-later
// Private character VMD, fixed layout. Only byte arrays owned by Python;
// no Blender structs, open files, asynchronous operations or global state.
#include <unordered_map>
#include <vector>
#include <array>
#include <string_view>

namespace {
using B=unsigned char;
using U=std::uint32_t;
constexpr size_t record_size=111, packed_size=32, max_tracks=32768;
static U read32(const B* p) noexcept { U v; std::memcpy(&v,p,4);return v; }
static std::string_view label(const B* p) noexcept {
    return {reinterpret_cast<const char*>(p),15};
}
}
// Group one bounded chunk. For each channel return the first name index and
// a half-open range into packed in order of first appearance. Never sort
// keys or use C-string comparisons (Shift-JIS aliases and padding matter).
extern "C" __declspec(dllexport) int __cdecl dense_group_v1(
    const B* src,size_t size,B* packed,size_t length,U* groups,size_t words) noexcept {
    const size_t n=size/record_size;
    if (!src || !packed || !groups || n==0 || n>262144 || size%record_size ||
        length!=packed_size*n || words!=3*max_tracks) return 0;
    try {
        std::unordered_map<std::string_view,U> ids;
        ids.reserve(2048);
        std::vector<U> indexes(n);
        const B* pat=src+47;
        for (size_t i=0; i<n; ++i) {
            const B* row=src+i*record_size;
            if (std::memcmp(row+47,pat,64)) return 0;
            const auto entry=ids.try_emplace(label(row),static_cast<U>(ids.size()));
            const U id=entry.first->second;
            if (id>=max_tracks) return 0;
            U* meta=groups+3*id;
            if (entry.second) {meta[0]=static_cast<U>(i);meta[1]=0;}
            ++meta[1];
            indexes[i]=id;
        }
        U total=0;
        for (size_t i=0; i<ids.size(); ++i) {
            U* meta=groups+3*i;
            const U count=meta[1];
            meta[1]=meta[2]=total;
            total+=count;
        }
        if (total!=n) return 0;
        for (size_t i=0; i<n; ++i) {
            const U dest=groups[indexes[i]*3+2]++;
            if (dest>=n) return 0;
            std::memcpy(packed+dest*packed_size,src+i*record_size+15,packed_size);
        }
        return static_cast<int>(ids.size());
    } catch (...) { return 0; }
}

// Only sorted native captures: trim the prefix, report the original key
// on each side of the cut. Interpolation, idle channels, display and IK
// restoration are still implemented by the original Python code.
extern "C" __declspec(dllexport) int __cdecl dense_trim_v1(
    const B* file,size_t size,U cut,size_t first,B* dest,size_t length,U* pairs,size_t words) noexcept {
    if (!file || !dest || !pairs || !cut || size<54 || words!=2*max_tracks) return 0;
    const size_t n=read32(file+50);
    if (n==0 || n>16000000 || first==0 || first>=n || (size-54)/record_size<n ||
        (n-first)*record_size!=length) return 0;
    const B* src=file+54;
    try {
        std::unordered_map<std::string_view,U> ids;
        ids.reserve(2048);
        U last=0;
        for (size_t i=0;i<first;++i) {
            const B* row=src+record_size*i;
            const U tick=read32(row+15);
            if (tick>=cut || tick<last) return 0;
            last=tick;
            auto entry=ids.try_emplace(label(row),static_cast<U>(ids.size()));
            const U id=entry.first->second;
            if (id>=max_tracks) return 0;
            U* pair=pairs+2*id;
            if (entry.second) {pair[0]=static_cast<U>(i);pair[1]=static_cast<U>(n);}
            else if (tick>read32(src+record_size*pair[0]+15)) pair[0]=static_cast<U>(i);
        }
        size_t missing=ids.size();
        for (size_t i=first;i<n;++i) {
            const B* row=src+record_size*i;
            const U tick=read32(row+15);
            if (tick<cut || tick<last) return 0;
            last=tick;
            if (missing) {
                const auto found=ids.find(label(row));
                if (found!=ids.end()) {
                    U& j=pairs[2*found->second+1];
                    if (j==n) {j=static_cast<U>(i);--missing;}
                }
            }
            B* out=dest+record_size*(i-first);
            const U shifted=tick-cut;
            std::memcpy(out,row,record_size);
            std::memcpy(out+15,&shifted,4);
        }
        return static_cast<int>(ids.size());
    } catch (...) { return 0; }
}
