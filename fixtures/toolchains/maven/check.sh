set -eu
mvn -B --strict-checksums org.apache.maven.plugins:maven-dependency-plugin:3.8.1:copy-dependencies
mkdir -p target/classes
javac -cp 'target/dependency/*' -d target/classes Check.java
java -cp 'target/classes:target/dependency/*' Check
