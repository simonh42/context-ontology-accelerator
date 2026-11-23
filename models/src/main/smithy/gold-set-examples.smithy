// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
$version: "2"

namespace com.amazon.semanticcontext.ontologyinduction

apply GetGoldSetUploadUrl @examples([
    {
        title: "Get an upload URL for a gold set"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", proposalId: "7c2e9a1b-4d6f-4b8a-9e3c-1f0a2b5d7c9e" }
        output: { uploadId: "0f5e9a3c-2b7d-4e1a-9c8b-6d4f2a1e3b5c", putUrl: "https://example-bucket.s3.amazonaws.com/gold-sets/upload.yaml?X-Amz-Signature=example" }
    }
])

apply StartGoldSetValidation @examples([
    {
        title: "Start a gold set job with four agent sessions"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", proposalId: "7c2e9a1b-4d6f-4b8a-9e3c-1f0a2b5d7c9e", uploadId: "0f5e9a3c-2b7d-4e1a-9c8b-6d4f2a1e3b5c", maxSessions: 4, timeoutMinutes: 60 }
        output: { jobId: "c5e8f2b3-7d4a-4f0c-9b3e-6a1d8c2f4e0b", proposalId: "7c2e9a1b-4d6f-4b8a-9e3c-1f0a2b5d7c9e", status: "pending", createdAt: "2026-11-22T14:30:00Z" }
    }
])

apply GetGoldSetValidationJob @examples([
    {
        title: "Get a completed gold set job"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", proposalId: "7c2e9a1b-4d6f-4b8a-9e3c-1f0a2b5d7c9e", jobId: "c5e8f2b3-7d4a-4f0c-9b3e-6a1d8c2f4e0b" }
        output: {
            jobId: "c5e8f2b3-7d4a-4f0c-9b3e-6a1d8c2f4e0b"
            proposalId: "7c2e9a1b-4d6f-4b8a-9e3c-1f0a2b5d7c9e"
            status: "completed"
            createdAt: "2026-11-22T14:30:00Z"
            updatedAt: "2026-11-22T14:41:10Z"
            goldSetName: "orders-gold-set"
            trainCount: 2
            holdoutCount: 1
            trainPassedBefore: 1
            holdoutPassedBefore: 0
            trainPassedAfter: 2
            holdoutPassedAfter: 1
            sessions: [
                {
                    session: 1
                    summary: "2/2 questions pass"
                    trainPassed: 2
                    holdoutPassed: 1
                    seconds: 312
                }
            ]
            questions: [
                {
                    id: "q1"
                    split: "train"
                    question: "How many orders shipped in 2025?"
                    passedBefore: true
                    passedAfter: true
                    reason: "number 1520 found"
                    sql: "SELECT count(*) FROM orders WHERE shipped_year = 2025"
                    generated: "1520"
                }
            ]
            triplesAdded: 24
            triplesRemoved: 0
            applied: false
        }
    }
])

apply ApplyGoldSetResult @examples([
    {
        title: "Save a gold set job's fixed ontology to its proposal"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", proposalId: "7c2e9a1b-4d6f-4b8a-9e3c-1f0a2b5d7c9e", jobId: "c5e8f2b3-7d4a-4f0c-9b3e-6a1d8c2f4e0b" }
        output: { proposalId: "7c2e9a1b-4d6f-4b8a-9e3c-1f0a2b5d7c9e", status: "pending" }
    }
])

apply StartGoldSetConfirmation @examples([
    {
        title: "Confirm a gold set job in a scratch namespace"
        input: { namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", proposalId: "7c2e9a1b-4d6f-4b8a-9e3c-1f0a2b5d7c9e", jobId: "c5e8f2b3-7d4a-4f0c-9b3e-6a1d8c2f4e0b" }
        output: {
            jobId: "c5e8f2b3-7d4a-4f0c-9b3e-6a1d8c2f4e0b"
            confirmation: { status: "pending" }
        }
    }
])
