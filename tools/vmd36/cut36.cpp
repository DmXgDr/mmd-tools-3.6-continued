// Private VMD buffering accelerator for the disposable Blender 3.6 worker.
// Input and output are flat byte spans, never Blender/MMD structures.
// A rejected channel is returned IN FULL for the original Python algorithm.
#include <cstdint>
#include <cstring>
#include <vector>
#include <string_view>
#include <unordered_map>
#include <algorithm>

namespace {
using Byte = unsigned char;
using U = std::uint32_t;
constexpr size_t stride = 111, max_tracks = 32768, max_keys = 8000000, max_cuts = 64;
constexpr U absent = 0xffffffffu;
U tick(const Byte* record) noexcept {
    U value;
    std::memcpy(&value, record+15, sizeof(value));
    return value;
}
std::string_view name(const Byte* record) noexcept {
    const auto* p = reinterpret_cast<const char*>(record);
    const auto* end = static_cast<const char*>(std::memchr(p, 0, 15));
    return {p, end ? size_t(end-p) : 15};
}
struct Window { U from, until, post, removed, early; };
}

// windows: [inclusive start, exclusive end, destination tick of new pose].
// result per channel: [record count, needs Python, index of each post or absent].
// Channels are ordered by first appearance. Output never exceeds the input.
extern "C" __declspec(dllexport) int __cdecl cut_compact_v1(
    const Byte* src, size_t bytes, const U* windows, size_t words, U factor,
    Byte* dst, size_t capacity, U* result, size_t result_words) noexcept {
    const size_t n = bytes / stride, cuts = words/3, pitch = 2 + cuts;
    if (!src || !windows || !dst || !result || !n || n > max_keys ||
        bytes % stride || bytes != capacity || !cuts || cuts > max_cuts ||
        words % 3 || result_words != max_tracks*pitch || (factor != 1 && factor != 2)) return 0;
    Window spans[max_cuts];
    U removed = 0;
    for (size_t i=0;i<cuts;++i) {
        const U start = windows[i*3], stop = windows[i*3+1], post = windows[i*3+2];
        if (post < factor || !start || start >= stop || (i && start <= spans[i-1].until) ||
            start < removed || post < start-removed || post-(start-removed) >= factor) return 0;
        const U early = post-(start-removed);
        removed += stop-start; // disjoint unsigned ranges, at most UINT32_MAX
        spans[i] = {start,stop,post,removed,early};
    }
    try {
        // Index only; leave the 111-byte VMD records in the caller's memory.
        std::unordered_map<std::string_view,U> ids;
        ids.reserve(2048);
        std::vector<std::vector<U>> groups;
        groups.reserve(2048);
        for (U i=0;i<n;++i) {
            const auto entry=ids.try_emplace(name(src+size_t(i)*stride),U(groups.size()));
            if (entry.second) {
                if (groups.size()>=max_tracks) return 0;
                groups.emplace_back();
            }
            groups[entry.first->second].push_back(i);
        }
        size_t offset=0;
        for (const auto& rows: groups) {
            if (rows.size()>n-offset) return 0;
            Byte* out = dst+stride*offset;
            U* edges = result+2;
            std::fill_n(edges,cuts,absent);
            size_t window=0;
            U used=0, shift=0, previous=0;
            bool regular=true, first=true;
            for (const U i: rows) {
                const Byte* record=src+stride*i;
                const U t=tick(record);
                if (!first && t<=previous) { regular=false; break; }
                first=false;
                previous=t;
                while (window<cuts && t>=spans[window].until)
                    shift=spans[window++].removed;
                if (window<cuts && t>=spans[window].from) {
                    // On an odd 60 Hz cut, the first retained sample after
                    // the gap is the half step, NOT the full post pose.
                    edges[window]=used+spans[window].early;
                    continue;
                }
                const U dest=t-shift;
                Byte* target=out+stride*used++;
                std::memcpy(target,record,stride);
                std::memcpy(target+15,&dest,4);
            }
            // An active cut needs both original edge poses, and at 60 Hz
            // the intervening real sample. Missing/held edges require the
            // scalar interpolation code; never guess or fill with zeros.
            for (size_t j=0; regular && j<cuts; ++j) {
                const U pos=edges[j];
                if (pos==absent) continue;
                if (pos<factor || pos>=used) { regular=false; break; }
                for (U k=0;k<=factor;++k) {
                    if (tick(out+stride*(pos-k))!=spans[j].post-k) {
                        regular=false;
                        break;
                    }
                }
            }
            if (!regular) {
                used=0;
                for (const U i: rows)
                    std::memcpy(out+stride*used++,src+stride*i,stride);
            }
            if (!used) return 0;
            result[0]=used;
            result[1]=regular ? 0u : 1u;
            result+=pitch;
            offset+=used;
        }
        return int(groups.size());
    } catch (...) { return 0; }
}
