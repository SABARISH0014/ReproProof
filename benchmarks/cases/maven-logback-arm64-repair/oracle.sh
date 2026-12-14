#!/bin/sh
set -eu
export LC_ALL=C

fail() {
    printf 'REPROPROOF_FAILURE_CLASS=%s\n' "$1"
    exit "${2:-1}"
}

infrastructure() {
    printf 'INFRASTRUCTURE_ERROR\n'
    exit 75
}

cleanup() {
    chmod -R u+w "$work" 2>/dev/null || true
    rm -rf "$work" 2>/dev/null || true
}

valid_pom() {
    pattern='    <logback\.version>[0-9]+\.[0-9]+\.[0-9]+</logback\.version>'
    count=$(grep -Ecx "$pattern" pom.xml) && [ "$count" = 1 ] || return 1
    version_line=$(grep -Ex "$pattern" pom.xml) || return 1
    # Compare raw bytes so extra lines and CRLF fail even under Git Bash grep.
    while IFS= read -r line; do
        case "$line" in
            @LOGBACK_VERSION@) printf '%s\n' "$version_line" ;;
            *) printf '%s\n' "$line" ;;
        esac
    done > "$work/allowed-pom.xml" <<'POM'
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>example.reproproof</groupId>
  <artifactId>logbackcase</artifactId>
  <version>1.0</version>
  <packaging>jar</packaging>
  <properties>
    <project.build.sourceEncoding>UTF-8</project.build.sourceEncoding>
    <maven.compiler.source>1.8</maven.compiler.source>
    <maven.compiler.target>1.8</maven.compiler.target>
@LOGBACK_VERSION@
  </properties>
  <dependencies>
    <dependency>
      <groupId>ch.qos.logback</groupId>
      <artifactId>logback-classic</artifactId>
      <version>${logback.version}</version>
    </dependency>
  </dependencies>
  <build>
    <plugins>
      <plugin>
        <groupId>org.apache.maven.plugins</groupId>
        <artifactId>maven-resources-plugin</artifactId>
        <version>3.3.1</version>
      </plugin>
      <plugin>
        <groupId>org.apache.maven.plugins</groupId>
        <artifactId>maven-compiler-plugin</artifactId>
        <version>3.13.0</version>
      </plugin>
      <plugin>
        <groupId>org.apache.maven.plugins</groupId>
        <artifactId>maven-dependency-plugin</artifactId>
        <version>3.8.1</version>
      </plugin>
    </plugins>
  </build>
</project>
POM
    cmp -s pom.xml "$work/allowed-pom.xml"
}

source=src/main/java/example/Main.java
[ -f pom.xml ] && [ -f "$source" ] || fail InvalidManifest 2
work=$(mktemp -d /tmp/reproproof-maven.XXXXXXXX) || infrastructure
trap cleanup 0
valid_pom || fail InvalidManifest 2

project="$work/project"
mkdir -p "$project/src/main/java/example" "$work/repository" || infrastructure
cp pom.xml "$project/pom.xml" && cp "$source" "$project/$source" || infrastructure
printf '<settings/>\n' > "$work/settings.xml" || infrastructure
cd "$project" || infrastructure

unset MAVEN_ARGS MAVEN_CONFIG MAVEN_BASEDIR MAVEN_PROJECTBASEDIR MAVEN_EXT_CLASS_PATH
unset JAVA_TOOL_OPTIONS JDK_JAVA_OPTIONS _JAVA_OPTIONS CLASSPATH
export MAVEN_SKIP_RC=true MAVEN_OPTS="-Xmx768m"
mvn -version > "$work/version.log" 2>&1 || infrastructure
if ! mvn -B -ntp -s "$work/settings.xml" -gs "$work/settings.xml" \
    "-Dmaven.repo.local=$work/repository" compile dependency:build-classpath \
    "-Dmdep.outputFile=$work/cp.txt" > "$work/build.log" 2>&1; then
    if grep -Eq 'class file has wrong version [0-9.]+, should be [0-9.]+' "$work/build.log"; then
        fail JavaVersionTooOld
    fi
    # Keep client HTTP errors unclassified, except for HTTP 429.
    if grep -Eiv 'Could not transfer artifact.*status code:?[[:space:]]*4([013-9][0-9]|2[0-8])([^0-9]|$)' "$work/build.log" |
        grep -Eiq 'Could not transfer artifact.*(name resolution|Name or service not known|Unknown host|Network is unreachable|No route to host|Connection refused|Connection reset|timed out|handshake|SSLException|PKIX|status code:?[[:space:]]*(5[0-9]{2}|429)([^0-9]|$))|UnknownHostException|ConnectException|SocketTimeoutException'; then
        infrastructure
    fi
    fail UnclassifiedBuildFailure
fi

expected='logback ready'
classpath=$(cat "$work/cp.txt" 2>/dev/null) || infrastructure
java -cp "target/classes:$classpath" example.Main > "$work/app.out" 2> "$work/app.err" || fail AppFailure
printf '%s\n' "$expected" > "$work/expected" || infrastructure
cmp -s "$work/expected" "$work/app.out" || fail AppFailure
printf '%s\n' "$expected"
