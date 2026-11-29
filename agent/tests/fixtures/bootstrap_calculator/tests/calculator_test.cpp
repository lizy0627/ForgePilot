#include "calculator.hpp"
#include <cmath>
#include <cstdio>

int main() {
    struct Case { const char* name; double left; double right; double expected; };
    const Case cases[] = {
        {"positive", 2.0, 3.0, 5.0},
        {"negative", -2.0, -3.0, -5.0},
        {"zero", 0.0, 0.0, 0.0},
        {"floating", 0.1, 0.2, 0.3},
    };
    int failures = 0;
    for (const auto& test : cases) {
        const double actual = add(test.left, test.right);
        if (!std::isfinite(actual) || std::fabs(actual - test.expected) > 1e-12) {
            std::fprintf(stderr, "%s: expected %.12g, got %.12g\n", test.name, test.expected, actual);
            ++failures;
        }
    }
    return failures == 0 ? 0 : 1;
}
