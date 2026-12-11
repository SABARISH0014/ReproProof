#include <tl/expected.hpp>

int main() {
    const tl::expected<int, const char*> result = 42;
    return result.value() == 42 ? 0 : 1;
}
