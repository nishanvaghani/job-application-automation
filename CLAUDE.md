<!-- rtk-instructions v2 -->
# Command output

Command output here is condensed to save tokens, keeping every signal and
dropping costly noise. Treat it as the complete result: run commands
normally, and batch related commands into one call to avoid extra turns.
Truncated results state their recovery path in their own output. Re-run a
command as `rtk bypass <cmd>` only when its result is unusable: empty when
output was clearly expected, contradicting its exit code, or garbled.
<!-- /rtk-instructions -->

# Development rules

1. **TDD.** Write the test first and see it fail, then write the code that
   makes it pass. This applies to features and bug fixes.
2. **Unit tests are a must.** No code change is complete without unit tests
   that cover it.
3. **Integration tests.** Also test how the changed parts work together, not
   only each function alone.
4. **Security pass when a feature or development is completed.** Act as a
   security agent: try to break the finished work in every practical way,
   testing as multiple users (for example a normal user, several users at the
   same time, and an attacker).
5. **List, then ask.** List every problem the security pass finds. Fix them
   only after the user gives permission.
