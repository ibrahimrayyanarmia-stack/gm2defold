#!/bin/bash
# Build a Defold project with the bob builder bundled in the local Defold editor (no editor needed).
# usage: ./build.sh <project dir> [extra bob args]      e.g. ./build.sh ../MyGame
#
# The newest defold-*.jar and jdk-* found under $DEFOLD_DIR/packages are used, so the script keeps
# working after the editor updates itself. Override with environment variables if needed:
#   DEFOLD_DIR  Defold install (default /mnt/c/defold, i.e. C:\defold)
#   BOB_JAR     path to the defold-<sha>.jar
#   JAVA        path to java / java.exe
P="$(cd "$1" && pwd)" || exit 1; shift
DEFOLD_DIR="${DEFOLD_DIR:-/mnt/c/defold}"

newest() { ls -1dt "$@" 2>/dev/null | head -1; }

JAR="${BOB_JAR:-$(newest "$DEFOLD_DIR"/packages/defold-*.jar)}"
if [ -z "$JAVA" ]; then
  JDK="$(ls -1d "$DEFOLD_DIR"/packages/jdk-* 2>/dev/null | sort -V | tail -1)"
  JAVA="$JDK/bin/java.exe"
  [ -x "$JAVA" ] || JAVA="$JDK/bin/java"
fi
[ -f "$JAR" ]  || { echo "ERROR: no defold-*.jar in $DEFOLD_DIR/packages (set BOB_JAR)" >&2; exit 1; }
[ -x "$JAVA" ] || { echo "ERROR: no JDK in $DEFOLD_DIR/packages (set JAVA)" >&2; exit 1; }

# A Windows java.exe needs Windows paths.
case "$JAVA" in
  *.exe) to_native() { wslpath -w "$1"; } ;;
  *)     to_native() { echo "$1"; } ;;
esac

"$JAVA" --enable-native-access=ALL-UNNAMED -cp "$(to_native "$JAR")" com.dynamo.bob.Bob \
  --root "$(to_native "$P")" "$@" build 2>&1 \
  | grep -v "^Working\|Reading classes\|^ *[0-9]*% \|Cleaning engine\|Failed to clean up temp"
exit "${PIPESTATUS[0]}"
