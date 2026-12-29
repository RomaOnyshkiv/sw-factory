// Multibranch pipeline for Jenkins on the Raspberry Pi (arm64).
// Builds every discovered branch and PR. Stage logic lives in scripts/ci.sh. Setup: docs/ci.md.
pipeline {
    // Single-node Jenkins on the Pi: `any`. With extra agents, give the Pi a label
    // (e.g. `raspberry-pi`) and replace this with: agent { label 'raspberry-pi' }
    agent any

    options {
        disableConcurrentBuilds(abortPrevious: true)
        timeout(time: 90, unit: 'MINUTES')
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

        // T24: the images, built natively for this agent's architecture (arm64 on the Pi).
        stage('Images') {
            steps {
                script {
                    int rc = sh(script: 'scripts/ci.sh images', returnStatus: true)
                    if (rc == 3) {
                        unstable('Docker not available on agent: images not built')
                    } else if (rc != 0) {
                        error("Image build failed (exit ${rc})")
                    }
                }
            }
        }

        // fab --deploy docker with those images, and a whole task through the stack (SC-9 on the Pi).
        stage('Docker smoke') {
            steps {
                script {
                    int rc = sh(script: 'scripts/ci.sh smoke', returnStatus: true)
                    if (rc == 3) {
                        unstable('Docker or docker compose not available on agent: docker smoke skipped')
                    } else if (rc != 0) {
                        error("Docker smoke test failed (exit ${rc})")
                    }
                }
            }
        }

        // Only main and tags push, as <branch-or-tag>-arm64: the multi-arch tags belong to GitHub Actions.
        stage('Push images') {
            when {
                anyOf {
                    branch 'main'
                    buildingTag()
                }
            }
            environment {
                PUSH_TAG = "${env.TAG_NAME ?: env.BRANCH_NAME}"
                GHCR_OWNER = 'RomaOnyshkiv'
            }
            steps {
                withCredentials([usernamePassword(credentialsId: 'ghcr-push',
                                                  usernameVariable: 'GHCR_USER',
                                                  passwordVariable: 'GHCR_TOKEN')]) {
                    sh 'scripts/ci.sh push'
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
