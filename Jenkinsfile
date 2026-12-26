// Multibranch pipeline for Jenkins on the Raspberry Pi (arm64).
// Builds every discovered branch and PR. Stage logic lives in scripts/ci.sh. Setup: docs/ci.md.
pipeline {
    // Single-node Jenkins on the Pi: `any`. With extra agents, give the Pi a label
    // (e.g. `raspberry-pi`) and replace this with: agent { label 'raspberry-pi' }
    agent any

    options {
        disableConcurrentBuilds(abortPrevious: true)
        timeout(time: 45, unit: 'MINUTES')
        buildDiscarder(logRotator(numToKeepStr: '20', artifactNumToKeepStr: '5'))
        timestamps()
    }

    environment {
        REPORTS_DIR = 'reports'
        UV_NO_PROGRESS = '1'
        PYTHONDONTWRITEBYTECODE = '1'
    }

    stages {
        stage('Setup') {
            steps {
                sh 'scripts/ci.sh setup'
            }
        }

        stage('Lint & type check') {
            steps {
                sh 'scripts/ci.sh lint'
            }
        }

        stage('Unit tests') {
            steps {
                sh 'scripts/ci.sh unit'
            }
        }

        stage('Integration tests') {
            steps {
                script {
                    int rc = sh(script: 'scripts/ci.sh integration', returnStatus: true)
                    if (rc == 3) {
                        unstable('Docker not available on agent: integration tests skipped')
                    } else if (rc != 0) {
                        error("Integration tests failed (exit ${rc})")
                    }
                }
            }
        }
    }

    post {
        always {
            junit(testResults: 'reports/junit-*.xml', allowEmptyResults: true)
            recordCoverage(
                tools: [[parser: 'COBERTURA', pattern: 'reports/coverage.xml']],
                sourceCodeRetention: 'NEVER',
                skipPublishingChecks: true
            )
            archiveArtifacts(artifacts: 'reports/**', allowEmptyArchive: true, fingerprint: false)
        }
        cleanup {
            cleanWs(deleteDirs: true, notFailBuild: true, patterns: [[pattern: '.ci-venv/**', type: 'EXCLUDE']])
        }
    }
}
